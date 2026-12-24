# Design decisions behind `catch`

![](./handle_with_care.png)

This is a note about the `catch` NixOS module, which automates delivery from GitHub and deployment of `flake.nix`-based projects on NixOS. I hope this note will help you better understand the module design and, if necessary, change it to suit your needs.

For setup instructions see the [repository](https://github.com/mnmun/catch).

## The problem

I have a personal URL shortener web service, [`link`](https://www.link.mnmun.space), whose source lives on [GitHub](https://github.com/mnmun/link). The service runs on a VPS with NixOS, and I wanted every new version to be deployed automatically.

## Requirements and constraints

Testing each commit is straightforward: GitHub Actions can run the test suite on every push.

Delivery to the VPS is also simple: the NixOS configuration on the server is a flake with a `flake.lock` file. Running `nix flake lock --override-input link "github:mnmun/link/<sha>"` pins the `link` input to a specific commit, after which `nixos-rebuild switch` deploys the new version. If the build fails, I can restore `flake.lock` from `HEAD`.

What was missing is a signal telling the VPS that a new version is ready. I chose GitHub webhooks over polling the GitHub API: a webhook arrives immediately, and I do not need an extra service permanently querying GitHub. The webhook should be sent only after a successful workflow run on `main`. However, when using a webhook, there is a risk of out-of-order delivery, so the VPS should ask the GitHub API for the latest commit that passed CI.

Finally, `flake.lock` in the local Git repository (`services.catch.nixosRepo`) must be clean when a deploy starts, so the worker can safely commit it on success and restore it from HEAD on failure.

## Architecture at a glance

The flow looks like this:

```text
GitHub (webhook after successful workflow run)
  │
  V
Caddy (reverse proxy for POST https://<domain>/ ─> 127.0.0.1:<port>/deploy)
  │
  V
webhook.service ─> catch-trigger ─> pending/<project> (creates marker per updating project)
  │
  V
catch-deploy.path ─> catch-deploy.service (acquires exclusive flock to prevent parallel updates)
  │
  V
processing/<project> ─> GitHub API (resolves SHA of the latest successful push workflow run on the main branch)
  │
  V
nix flake lock --override-input ─> nixos-rebuild switch
  │
  V
git commit flake.lock ─> remove marker
```

Projects are declared in `services.catch.projects`:

```nix
services.catch.projects = {
  # Name of the root input in flake.nix
  catch = {
    enable = true;
    # GitHub repository
    repository = "mnmun/catch";
  };

  link = {
    enable = true;
    repository = "mnmun/link";
  };
};
```

With this configuration, `catch` updates both itself and `link`. The key of each entry must match the name of the corresponding root input in `flake.nix`. Enabled projects are rendered into a flat `projects.json` mapping project names to `owner/repo` strings. `catch-trigger` looks up the `owner/repo` from the webhook in this file to find the corresponding flake input name.

## Key decisions

### Why webhooks instead of polling?

A webhook gives minimal delay between a successful CI run and the deploy, and requires no background poller. The trade-off is that the receiver has to be reachable from the internet, authenticate incoming requests, and tolerate duplicate or out-of-order deliveries. The rest of the design is largely about handling those three things.

### Why resolve the SHA from the GitHub API instead of trusting the payload?

Webhook delivery order is not guaranteed. For example, if I deployed `workflow_run.head_sha` from the payload, a delayed webhook for an older successful run could overwrite a newer commit that was already deployed.

So the webhook passes only `repository.full_name` to `catch-trigger`; the marker it writes to the queue carries no commit at all. The target SHA is resolved at deploy time by `catch-deploy` via `GET /repos/$repo/actions/runs?branch=main&event=push&status=success&per_page=1` and taking `head_sha` of the first result - the most recent successful `push` workflow run on the `main` branch. GitHub's API can lag slightly behind the webhook, so `catch-deploy` retries resolution up to 3 times with a 60-second pause before dropping the marker.

### Why [`webhook`](https://github.com/adnanh/webhook) behind Caddy?

[`webhook`](https://github.com/adnanh/webhook) has a NixOS module that lets me describe the accepted webhooks declaratively. Inside `catch`, the receiver is configured like this:

```nix
services.webhook = {
  enable = true;
  ip = "127.0.0.1";
  port = cfg.port;
  urlPrefix = "";
  user = "catch";
  group = "catch";
  verbose = true;
  hooksTemplated.deploy = hook;
};
```

Caddy terminates TLS for `services.catch.caddy.domain`, forwards only `POST /` to `127.0.0.1:<port>/deploy` (everything else gets `404`), and the firewall opens ports `80` and `443`.

The `hook` definition requires six checks to pass, all combined with `and`:

1. `payload-hmac-sha256` - signature in `X-Hub-Signature-256` matches `WEBHOOK_SECRET`;
2. `X-GitHub-Event` is `workflow_run`;
3. `action` is `completed`;
4. `workflow_run.conclusion` is `success`;
5. `workflow_run.head_branch` is `main`;
6. `workflow_run.head_sha` matches `^[0-9a-f]{40}$`.

A request that fails any check gets `404`; a valid one gets `202` after queuing.

The webhook process is isolated from the rest of the system: it runs as the unprivileged `catch` user.

### Why a filesystem queue in `/run` with two directories?

I wanted the queue to live on `tmpfs` so it disappears on reboot, and to be self-healing after a crash so an interrupted deploy is not silently lost. `systemd-tmpfiles-setup.service` creates runtime directory (default `/run/catch`) and two subdirectories:

- `/run/<runtimeDirName>` - Holds `catch.lock`, created on first use by the `catch-deploy.service` and shared with `catch-rebuild`. The `catch` user can traverse it to reach `pending`, but cannot create or unlink files here, so `webhook.service` cannot tamper with the lock;
- `/run/<runtimeDirName>/pending` - The queue itself. `webhook.service` runs as `catch`, and this is the only host path it can write to (`ReadWritePaths = [ pendingDir ]`). `catch-deploy.path` watches this directory with `DirectoryNotEmpty`;
- `/run/<runtimeDirName>/processing` - In-flight area for the `catch-deploy.service`. `take_pending` moves one marker here before starting a deploy, so at most one marker is in progress and the `catch` user cannot read or modify it.

This split lets an unprivileged webhook receiver feed a root-only deployment pipeline without either side having write access to the other's state.

A marker is just an empty file whose name is the project name. `catch-trigger` validates `repository.full_name`, looks up the project in `projects.json`, creates a hidden temporary file `.<project>.tmp.$$`, and atomically moves it to `/run/<runtimeDirName>/pending/$project`. Queue readers skip hidden dotfiles, so an interrupted temporary file is harmless.

`catch-deploy.path` starts `catch-deploy.service` when a marker appears in `pending`. On startup, the worker calls `recover_processing` to move any marker left in `processing` by an interrupted run back into `pending`, so a deploy is never silently lost.

### Why a path unit and `flock`?

`catch-deploy.service` is a `Type=oneshot` root unit that depends on `network-online.target`. It takes an exclusive lock at the very beginning:

```bash
exec 9>"$LOCK_FILE"
flock 9
```

It then repeatedly calls `take_pending`, which moves one visible marker from `pending` to `processing`, updates and deploys that single project before taking the next one. When the service terminates, the path unit checks `DirectoryNotEmpty` again and starts the service again if markers remain.

The `flock` is an extra safeguard: it guarantees serialization with `catch-rebuild`, the manual script, which takes the same lock on `/run/<runtimeDirName>/catch.lock`. A manual rebuild and an automatic deploy can never run concurrently.

### Why fail fast on a dirty `flake.lock`?

Before each deploy, `catch-deploy` checks both staged and unstaged changes to `flake.lock`. A dirty `flake.lock` is a repository-wide problem: no project can be deployed until it is resolved, and retrying every incoming webhook would just fill the journal. So the worker clears visible markers from both `pending` and `processing` (`clear_queue`), logs the error, and exits with status `1`.

For failures scoped to a single project, the worker restores `flake.lock` from `HEAD` with `git restore --source=HEAD --staged --worktree -- flake.lock`, drops that project's marker, and continues with the next marker in the queue. This applies both to a failed `nix flake lock` and to a failed `nixos-rebuild switch`. On success, `flake.lock` is committed (if it changed) using `services.catch.gitUserName` and `services.catch.gitUserEmail`, and the marker is removed.

## Failure handling

| Situation                                   | Behavior                                                           |
|---------------------------------------------|--------------------------------------------------------------------|
| Worker interrupted mid-deploy               | `recover_processing` returns the marker to `pending` on next start |
| Dirty `flake.lock`                          | Clear `pending` and `processing`, log error, exit `1`              |
| Unknown project in a marker                 | Log error, drop marker, continue                                   |
| No valid SHA from the GitHub API            | Retry 3 times with a 60-second pause, drop marker, continue        |
| `flake.lock` unchanged for the resolved SHA | Retry 3 times with a 60-second pause, drop marker, continue        |
| `nix flake lock` fails                      | Restore `flake.lock` from `HEAD`, drop marker, continue            |
| `nixos-rebuild switch` fails                | Restore `flake.lock` from `HEAD`, drop marker, continue            |

## Manual rebuilds

The module also installs `catch-rebuild` into `environment.systemPackages`. If invoked as a non-root user, it re-executes itself with `sudo`, and it takes the same `flock` as `catch-deploy`:

```bash
catch-rebuild                 # rebuild current configuration without updating flake.lock
catch-rebuild nixpkgs catch   # update selected root flake.nix inputs, then rebuild
catch-rebuild --help          # show usage
```

With arguments, it checks that every name is a root input of `flake.lock` and that `flake.lock` is clean, runs `nix flake update <inputs...>`, rebuilds the system, and commits `flake.lock` if it changed. On failure it restores `flake.lock` from `HEAD`.
