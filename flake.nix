{
  inputs = {
    nixpkgs = {
      url = "https://channels.nixos.org/nixos-unstable/nixexprs.tar.zst";
    };
    flake-utils = {
      url = "github:numtide/flake-utils";
    };
  };

  outputs =
    {
      nixpkgs,
      flake-utils,
      ...
    }:
    flake-utils.lib.eachDefaultSystem (
      system:
      let
        pkgs = import nixpkgs {
          inherit system;
        };

        pythonEnv = pkgs.python313.withPackages (
          ps: with ps; [
            websockets
            pyyaml
            typing-extensions
            pathspec
            schema
            bsdiff4
          ]
        );

      in
      {
        devShells = {
          default = pkgs.mkShell {
            packages = with pkgs; [
              pythonEnv
            ];
          };
        };
      }
    );
}
