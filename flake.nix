{
  inputs = {
    nixpkgs.url = "github:nixos/nixpkgs/nixos-unstable";
    git-hooks.url = "github:cachix/git-hooks.nix";

    pyproject-nix = {
      url = "github:pyproject-nix/pyproject.nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };

    uv2nix = {
      url = "github:pyproject-nix/uv2nix";
      inputs.pyproject-nix.follows = "pyproject-nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };

    pyproject-build-systems = {
      url = "github:pyproject-nix/build-system-pkgs";
      inputs.pyproject-nix.follows = "pyproject-nix";
      inputs.uv2nix.follows = "uv2nix";
      inputs.nixpkgs.follows = "nixpkgs";
    };
  };

  outputs =
    {
      self,
      nixpkgs,
      git-hooks,
      pyproject-nix,
      uv2nix,
      pyproject-build-systems,
      ...
    }:
    let
      inherit (nixpkgs) lib;
      forAllSystems = lib.genAttrs lib.systems.flakeExposed;

      workspace = uv2nix.lib.workspace.loadWorkspace { workspaceRoot = ./.; };

      overlay = workspace.mkPyprojectOverlay {
        sourcePreference = "wheel";
      };

      editableOverlay = workspace.mkEditablePyprojectOverlay {
        root = "$REPO_ROOT";
      };

      pythonSets = forAllSystems (
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
          python = pkgs.python312;
        in
        (pkgs.callPackage pyproject-nix.build.packages {
          inherit python;
        }).overrideScope
          (
            lib.composeManyExtensions [
              pyproject-build-systems.overlays.wheel
              overlay
            ]
          )
      );

      check =
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
          pythonSet = pythonSets.${system};
          testEnv = pythonSet.mkVirtualEnv "test-env" workspace.deps.default;

          pythonTest = pkgs.writeShellApplication {
            name = "python-test";
            runtimeInputs = [
              testEnv
              pkgs.python312Packages.pytest
              pkgs.coreutils
            ];
            text = ''
              export PYTHONPATH="${testEnv}/${pythonSet.python.sitePackages}''${PYTHONPATH:+:$PYTHONPATH}"

              python -m compileall -q mdtohtml.py

              tmp="$(mktemp -d)"
              trap 'rm -rf "$tmp"' EXIT
              python mdtohtml.py mnmun -o "$tmp/out" --strict
            '';
          };
        in
        git-hooks.lib.${system}.run {
          src = ./.;

          hooks = {
            python-test = {
              enable = true;
              name = "python-test";
              entry = "${pythonTest}/bin/python-test";
              pass_filenames = false;
              stages = [ "pre-commit" ];
              verbose = true;
              files = "\\.(py|md|html|css|toml)$|^mnmun/|^uv\\.lock$|^pyproject\\.toml$";
              excludes = [
                "^output/"
                "__pycache__/"
                "^result"
              ];
            };
          };
        };
    in
    {
      checks = forAllSystems (system: {
        pre-commit-check = check system;
      });

      packages = forAllSystems (
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
          pythonSet = pythonSets.${system};
          inherit (pkgs.callPackages pyproject-nix.build.util { }) mkApplication;
        in
        {
          default = mkApplication {
            venv = pythonSet.mkVirtualEnv "env" workspace.deps.default;
            package = pythonSet.mdtohtml;
          };
          mdtohtml = self.packages.${system}.default;
        }
      );

      apps = forAllSystems (system: {
        default = {
          type = "app";
          program = "${self.packages.${system}.default}/bin/mdtohtml";
        };
      });

      devShells = forAllSystems (
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
          pythonSet = pythonSets.${system}.overrideScope editableOverlay;
          virtualenv = pythonSet.mkVirtualEnv "dev-env" workspace.deps.all;
          preCommitCheck = check system;
        in
        {
          default = pkgs.mkShell {
            packages = [
              virtualenv
              pkgs.uv
              pkgs.python312Packages.pytest
              pkgs.lazygit
            ];
            env = {
              UV_NO_SYNC = "1";
              UV_PYTHON = pythonSet.python.interpreter;
              UV_PYTHON_DOWNLOADS = "never";
            };
            shellHook = ''
              unset PYTHONPATH
              export REPO_ROOT=$(git rev-parse --show-toplevel 2>/dev/null || pwd)
              ${preCommitCheck.shellHook}
            '';
          };
        }
      );
    };
}
