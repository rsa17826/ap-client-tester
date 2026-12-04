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
        packages = {
          default = pkgs.stdenv.mkDerivation {
            pname = "ap-client-tester";
            version = "1";
            src = ./.;
            nativeBuildInputs = with pkgs; [ makeWrapper ];
            dontBuild = true;
            dontWrapGApps = true;
            installPhase = ''
              mkdir -p $out/share/ap-client-tester
              cp -r . $out/share/ap-client-tester
            '';
            postFixup = ''
              makeWrapper ${pythonEnv}/bin/python $out/bin/ap-client-tester \
                --add-flags $out/share/ap-client-tester/ap_test_server.py \
                "''${gappsWrapperArgs[@]}"
            '';
            meta = {
              mainProgram = "ap-client-tester";
            };
          };
        };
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
