{ pkgs, lib, ... }:
let
  switcherScript = pkgs.writeScriptBin "karabiner-profile-switcher" ''
    #!${pkgs.python3}/bin/python3
    ${builtins.readFile ./karabiner/profile-switcher.py}
  '';
in
{
  home.packages = [ switcherScript ];

  # Karabiner-Elements rewrites karabiner.json itself (from its Settings UI,
  # and from `karabiner_cli --select-profile` in the profile switcher), so it
  # can't be a read-only symlink into the nix store. Install a writable copy
  # instead; each activation resets it to the version in this repo.
  home.activation.karabinerConfig = lib.hm.dag.entryAfter [ "linkGeneration" ] ''
    target="$HOME/.config/karabiner/karabiner.json"
    run mkdir -p "$(dirname "$target")"
    run rm -f "$target"
    run install -m 600 ${./karabiner/karabiner.json} "$target"
  '';
  home.file.".config/karabiner-profile-switcher/config.json".source = ./karabiner/profile-switcher-config.json;

  launchd.agents.karabiner-profile-switcher = {
    enable = true;
    config = {
      ProgramArguments = [ "${switcherScript}/bin/karabiner-profile-switcher" ];
      RunAtLoad = true;
      KeepAlive = true;
      StandardOutPath = "/tmp/karabiner-profile-switcher.log";
      StandardErrorPath = "/tmp/karabiner-profile-switcher.log";
    };
  };
}
