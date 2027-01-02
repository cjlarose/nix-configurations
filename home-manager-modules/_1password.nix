{ config, lib, pkgs, ... }:

let
  cfg = config.cjlarose._1password;
  isDarwin = pkgs.stdenv.hostPlatform.isDarwin;

  # Where the desktop app serves its SSH agent, and the signer it ships for
  # git's SSH signing. On Linux both come from the app the host installs
  # (programs._1password-gui on NixOS), and the agent answers only while that
  # app is running in the desktop session; a request while it is locked
  # raises an unlock prompt on that screen.
  agentSocket =
    if isDarwin
    then "~/Library/Group Containers/2BUA8C4S2C.com.1password/t/agent.sock"
    else "~/.1password/agent.sock";
  sshSignProgram =
    if isDarwin
    then "/Applications/1Password.app/Contents/MacOS/op-ssh-sign"
    else "${cfg.guiPackage}/bin/op-ssh-sign";

  # On Linux, only outside an ssh session. Inside one, the agent forwarded
  # from the machine you came from is the one to use: the app's approval
  # prompt would appear on this machine's screen, where you can't see it,
  # and without the app running there is no agent at all.
  sshConfig =
    if isDarwin
    then ''
      IdentityAgent "${agentSocket}"
    ''
    else ''
      Match exec "test -z \"$SSH_CONNECTION\""
        IdentityAgent "${agentSocket}"
    '';
in {
  options.cjlarose._1password = {
    signingKey = lib.mkOption {
      type = lib.types.str;
      description = "SSH public key for git commit signing via 1Password";
    };

    guiPackage = lib.mkOption {
      type = lib.types.package;
      default = pkgs._1password-gui;
      defaultText = lib.literalExpression "pkgs._1password-gui";
      description = ''
        The 1Password desktop app whose op-ssh-sign git signs with, on Linux.
        Match the host's programs._1password-gui.package. Unused on macOS,
        where the app is installed outside Nix.
      '';
    };
  };

  config = {
    home.packages = [
      (pkgs._1password-cli or pkgs._1password)
    ];

    # The app reads this from the same path on macOS and Linux.
    home.file.".config/1Password/ssh/agent.toml".source = ./_1password/agent.toml;

    programs.ssh.extraConfig = sshConfig;

    programs.git = {
      signing = {
        key = cfg.signingKey;
        signByDefault = false;
      };
      settings = {
        gpg.format = "ssh";
        "gpg \"ssh\"" = {
          program = sshSignProgram;
        };
      };
    };
  };
}
