# Design decisions behind [`catch`](https://github.com/mnmun/catch)

![](./handle_with_care.png)

This is a note about the [`catch`](https://github.com/mnmun/catch) [NixOS](https://nixos.org/) module, which automates delivery from GitHub and deployment of `flake.nix`-based projects on NixOS. The [`catch`](https://github.com/mnmun/catch) relies on **systemd** for process supervision, path-triggered queue activation, and runtime directory setup. It **will not work** on non-systemd systems or standalone [Nix](https://nix.dev/) installations outside NixOS.

I hope this note will help you better understand the module design and, if necessary, change it to suit your needs.

For setup instructions see the [repository](https://github.com/mnmun/catch).

## The problem

I have a personal URL shortener web service, [`link`](https://www.link.mnmun.space), whose source lives on [GitHub](https://github.com/mnmun/link). The service runs on a VPS with NixOS, and I wanted every new version to be deployed automatically.

## Requirements and constraints

Testing each commit is straightforward: GitHub Actions can run the test suite on every push.

Delivery to the VPS is also simple: the NixOS configuration on the server is a flake with a `flake.lock` file. Running `nix flake lock --override-input link "github:mnmun/link/<sha>"` pins the `link` input to a specific commit, after which `nixos-rebuild switch` deploys the new version. If the build fails, I can restore `flake.lock` from `HEAD`.

What was missing is a signal telling the VPS that a new version is ready. I chose GitHub webhooks over polling the GitHub API: a webhook arrives immediately, and I do not need an extra service permanently querying GitHub. The webhook should be sent only after a successful workflow run on `main`. However, when using a webhook, there is a risk of out-of-order delivery, so the VPS should ask the GitHub API for the latest commit that passed CI.

Finally, `flake.lock` in the local git repository must be clean when a deploy starts, so the worker can safely commit it on success and restore it from HEAD on failure.

## Architecture at a glance

![](./bulb.png)

### Flow

#### I

GitHub sends a signed webhook after a successful workflow run on the `main` branch in a configured repository to the specified domain.

#### II

[`Caddy`](https://caddyserver.com/) terminates TLS and forwards `POST /` from `<domain>/` to the local [`webhook`](https://github.com/adnanh/webhook) server at `127.0.0.1:<port>/deploy`.

#### III

`webhook.service` verifies the webhook and runs the `catch-trigger` bash-script, passing the repository name from the payload.

#### IV

`catch-trigger` maps the repository name to a configured `flake.nix` input name and puts it in the queue.

#### V

`catch-deploy.path` watches the queue and starts `catch-deploy.service` when it becomes non-empty.

#### VI

`catch-deploy.service` updates `flake.lock` to the latest successful CI commit from the GitHub API for an input from the queue and runs `nixos-rebuild switch`. On success, `flake.lock` is committed, and on failure it is restored from HEAD.

### Inputs

With this configuration, [`catch`](https://github.com/mnmun/catch) updates both itself and [`link`](https://github.com/mnmun/link):

```nix
services.catch = {
  # flake.nix inputs that can be updated using the service
  inputs = {
    # Name in flake.nix inputs
    link = {
      # GitHub repository: owner/repo
      repository = "mnmun/link";

      # Enable this flake.nix input for automatic updates (default: true)
      # enable = true;
    };

    # Name in flake.nix inputs
    catch = {
      # GitHub repository: owner/repo
      repository = "mnmun/catch";

      # Enable this flake.nix input for automatic updates (default: true)
      # enable = true;
    };
  };
};
```

The key of each entry must match the name of the corresponding root input in `flake.nix`.

## Key decisions

![](./question.png)

### Why [`webhook`](https://github.com/adnanh/webhook)?

[`Webhook`](https://github.com/adnanh/webhook) is a lightweight server that provides the functionality I needed for filtering incoming webhooks, and there is already a NixOS module that makes configuration simple:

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

With the configuration above, the server binds to `127.0.0.1:<port>` (with `8081` port by default) and serves the `hook` at `/deploy`.

The `hook` definition requires all six checks to pass for an incoming webhook:

1. `payload-hmac-sha256` - signature in `X-Hub-Signature-256` matches `WEBHOOK_SECRET`;
2. `X-GitHub-Event` - `workflow_run`;
3. `action` - `completed`;
4. `workflow_run.conclusion` - `success`;
5. `workflow_run.head_branch` - `main`;
6. `workflow_run.head_sha` - matches `^[0-9a-f]{40}$`.

A request that fails any check gets `404`; a valid one gets `202` after queuing.

### Why [`caddy`](https://caddyserver.com/)?

[`Webhook`](https://github.com/adnanh/webhook) is a plain-HTTP server, so for safety reasons the default setup exposes an HTTPS endpoint with a valid TLS certificate. For this role [`caddy`](https://caddyserver.com/) was chosen - a web server and reverse proxy with automatic HTTPS that obtains and renews certificates via Let's Encrypt, so no manual certificate maintenance is required:

```nix
services.caddy = lib.mkIf cfg.caddy.enable {
  enable = true;
  virtualHosts.${cfg.caddy.domain}.extraConfig = ''
    @hook {
      method POST
      path /
    }
    handle @hook {
      rewrite * /deploy
      reverse_proxy 127.0.0.1:${toString cfg.port}
    }

    handle {
      respond 404
    }
  '';
};
```

In the configuration above, [`caddy`](https://caddyserver.com/) terminates TLS for `services.catch.caddy.domain`, accepts only `POST /`, rewrites the path to `/deploy`, reverse-proxies the request to the local `webhook` server at `127.0.0.1:<port>` and returns `404` for everything else.

In addition, the module opens ports `80` and `443` in the firewall if [`caddy`](https://caddyserver.com/) is enabled:

```nix
networking.firewall.allowedTCPPorts = lib.mkIf cfg.caddy.enable [
  80
  443
];
```

If you want to use another reverse proxy (`nginx`, `Traefik`, `HAProxy`, ...), disable [`caddy`](https://caddyserver.com/) with `services.catch.caddy.enable = false;` and configure the equivalent settings manually in your server:

- Firewall rules for `80/443`;
- Routing `POST /` to `http://127.0.0.1:<services.catch.port>/deploy` and responding `404` to other methods or paths;
- Forwarding the request body and headers - especially `X-Hub-Signature-256`, `X-GitHub-Event` and `Content-Type: application/json` - unchanged, so webhook can verify the signature and trigger rules;
- Passing the backend status codes through to GitHub (`202` on a valid webhook, `404` on a rule mismatch).

### Why resolve the SHA from the GitHub API instead of trusting the payload?

Webhook delivery order is not guaranteed. For example, if I deployed `workflow_run.head_sha` from the payload, a delayed webhook for an older successful run could overwrite a newer commit that was already deployed.

So the webhook passes only `repository.full_name` to `catch-trigger`; the marker it writes to the queue carries no commit at all. The target SHA is resolved at deploy time by `catch-deploy` via `GET /repos/$repo/actions/runs?branch=main&event=push&status=success&per_page=1` and taking `head_sha` of the first result - the most recent successful `push` workflow run on the `main` branch.

GitHub's API can lag slightly behind the webhook, so `catch-deploy` retries resolution up to `services.catch.retryAttempts` times (default `10`) with a `services.catch.retryDelaySeconds`-second pause (default `60`) before dropping the marker.

### Why a filesystem queue in `/run`?

To implement a queue shared by multiple processes - `catch-trigger`, which adds an input to the queue, and `catch-deploy`, which takes inputs from it - the simplest approach is a dedicated directory where each file represents a queue item.

For convenience, I use two directories:

- `pending/` - inputs that still need to be updated in the system configuration;
- `processing/` - the single input currently being updated.

To make sure unprocessed files do not survive an abrupt reboot, both directories live under `/run/<runtimeDirName>/` (default `/run/catch/`):

- `/run/<runtimeDirName>/pending/`
- `/run/<runtimeDirName>/processing/`

The files are empty, and their names are the names of the inputs to update.

The `catch-deploy.path` unit watches `pending/` and starts `catch-deploy.service` when a new file appears there; the service then moves the input being processed from `pending/` to `processing/`.

### Why `flock`?

It is important to prevent concurrent configuration updates: suppose inputs `A` and `B` are updated at the same time, only one of them will end up in `flake.lock` - whichever process finishes last will overwrite the result of the other.

To avoid this, both scripts use an exclusive `flock` lock on `/run/<runtimeDirName>/catch.lock`. The lock is taken in the `catch-deploy` bash script and in `catch-rebuild` (described later):

```bash
exec 9>"$LOCK_FILE"
flock 9
```

### Why fail fast on a dirty `flake.lock`?

Before each input update, the repository containing `flake.nix` and `flake.lock` must be clean so the worker can safely commit `flake.lock` on success and restore it from HEAD on failure.

## Failure handling

![](./stop.png)

| Situation                                   | Behavior                                                                                                              |
|---------------------------------------------|-----------------------------------------------------------------------------------------------------------------------|
| Worker interrupted mid-deploy               | `recover_processing` returns the marker to `pending/` on next start                                                    |
| Dirty `flake.lock`                          | Clear `pending/` and `processing/`, log error, exit `1`                                                                 |
| Unknown project in a marker                 | Log error, drop marker, continue                                                                                      |
| No valid SHA from the GitHub API            | Retry up to `retryAttempts` times (default 10) with a `retryDelaySeconds` pause (default 60 s), drop marker, continue |
| `flake.lock` unchanged for the resolved SHA | Retry up to `retryAttempts` times (default 10) with a `retryDelaySeconds` pause (default 60 s), drop marker, continue |
| `nix flake lock` fails                      | Restore `flake.lock` from HEAD, drop marker, continue                                                               |
| `nixos-rebuild switch` fails                | Restore `flake.lock` from HEAD, drop marker, continue                                                               |

## Manual rebuilds

![](./road_work.png)

As described above in the section [why `flock`](#why-flock), configuration updates must be serialized with `flock`. Even with automatic delivery and deployment in place, there are situations that require updating the configuration manually. For this, the module installs the `catch-rebuild` bash script, which takes the same `flock` lock on the shared `$LOCK_FILE`, so a manual rebuild cannot run concurrently with an automatic deploy:

```bash
catch-rebuild                 # select root flake.nix inputs via cli tool, then rebuild
catch-rebuild nixpkgs catch   # update selected root flake.nix inputs, then rebuild
catch-rebuild --help          # show usage
```

When the `catch-rebuild` script is used without arguments, it invokes the tool [`keek`](https://github.com/mnmun/keek), which allows you to select the specific `flake.nix` inputs you wish to update. If no inputs are selected, the system is rebuilt without updating `flake.lock`.

On success, `flake.lock` is committed; on failure, it is automatically restored from HEAD.
