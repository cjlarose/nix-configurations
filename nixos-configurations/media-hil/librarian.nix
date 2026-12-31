{ pkgs, ... }:

# What the media-ops guest on ns1010301 (CJL-89) may do on media-hil: one
# SSH key, logging in as the unprivileged media-ops user, whose forced
# command (librarian/media-librarian-ssh.py) forwards allowlisted
# Transmission RPC calls and runs library operations as jellyfin
# (librarian/media-librarian.py) through a sudo rule for that one program.
# It never gets a shell or a port forward. Under completed/ it can read, and
# have Transmission download new torrents into their own directories; it
# cannot change what is already there.

let
  jellyfinRefresh = pkgs.writeShellScriptBin "jellyfin-refresh" ''
    set -euo pipefail
    source /persistence/secrets/jellyfin.env
    ${pkgs.curl}/bin/curl -sf -o /dev/null \
      -X POST "http://localhost:8096/Library/Refresh" \
      -H "Authorization: MediaBrowser Token=\"$JELLYFIN_API_KEY\""
    echo "Library scan triggered"
  '';

  # E501 because the substituted store paths run past 79 columns; W503
  # because PEP 8 now prefers a line break before a binary operator.
  librarian = pkgs.writers.writePython3Bin "media-librarian" { flakeIgnore = [ "E501" "W503" ]; } (
    builtins.replaceStrings [ "@ffprobe@" ] [ "${pkgs.ffmpeg}/bin/ffprobe" ]
      (builtins.readFile ./librarian/media-librarian.py));

  librarianSsh = pkgs.writers.writePython3Bin "media-librarian-ssh" { flakeIgnore = [ "E501" "W503" ]; } (
    builtins.replaceStrings [ "@librarian@" "@refresh@" ] [
      "${librarian}/bin/media-librarian"
      "${jellyfinRefresh}/bin/jellyfin-refresh"
    ] (builtins.readFile ./librarian/media-librarian-ssh.py));

  mediaOpsKey = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAINIqw4VP82/qYwnTcjfVLxqZNLATNH2FzRCVDqxe+TOD media-ops@media-ops";
in
{
  # Also run by hand (sudo jellyfin-refresh) and by the media skills.
  environment.systemPackages = [ jellyfinRefresh ];

  users.users.media-ops = {
    isSystemUser = true;
    group = "media-ops";
    # sshd runs the forced command through the login shell, so it needs a
    # real one; the forced command is all it ever runs.
    shell = pkgs.bashInteractive;
    openssh.authorizedKeys.keys = [
      ''restrict,command="${librarianSsh}/bin/media-librarian-ssh" ${mediaOpsKey}''
    ];
  };
  users.groups.media-ops = { };

  # Holds the lock media-librarian-ssh takes around torrent-add.
  systemd.tmpfiles.settings."10-media-librarian"."/run/media-librarian".d = {
    user = "media-ops";
    group = "media-ops";
    mode = "0700";
  };

  security.sudo.extraRules = [
    {
      users = [ "media-ops" ];
      runAs = "jellyfin";
      commands = [{ command = "${librarian}/bin/media-librarian"; options = [ "NOPASSWD" ]; }];
    }
    {
      users = [ "media-ops" ];
      runAs = "root";
      # The empty "" allows it only with no arguments.
      commands = [{ command = "${jellyfinRefresh}/bin/jellyfin-refresh \"\""; options = [ "NOPASSWD" ]; }];
    }
  ];
}
