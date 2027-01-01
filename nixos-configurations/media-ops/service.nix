{ pkgs, ... }:

# The media request service's API (service/media_ops/api.py): the source of
# truth for requests, their torrents, library items and Compact jobs, in
# SQLite on the state share. Miffy (hermes, 10.0.0.5) and Claude Code
# (ns1010301, 10.0.0.1) are its clients, each with its own bearer token
# (`sudo media-ops-token <client>` prints a new one). The resolver and the
# download watcher, and later the Compact queue, run as their own units
# against the same database.

let
  mediaOps = pkgs.python3Packages.buildPythonApplication {
    pname = "media-ops";
    version = "0.1.0";
    pyproject = true;
    src = ./service;
    build-system = [ pkgs.python3Packages.setuptools ];
    nativeCheckInputs = [ pkgs.python3Packages.unittestCheckHook ];
    unittestFlags = [ "-s" "tests" ];
  };

  # The same scraper the host's searching-hd-torrents skill runs.
  hdt = pkgs.writers.writePython3Bin "hdt" {
    libraries = with pkgs.python3Packages; [ beautifulsoup4 lxml ];
    flakeIgnore = [ "E501" ];
  } (builtins.readFile ../ns1010301/bin/hdt.py);

  listen = "10.0.0.7:8470";
  tokens = "/persistence/secrets/api-tokens";
  # HDT_USERNAME= and HDT_PASSWORD=, copied in by hand like the host's
  # ~/.config/hd-torrents/credentials. root's alone on disk; the resolver
  # gets a copy through LoadCredential= for as long as it runs.
  hdtCredentials = "/persistence/secrets/hdt-credentials";

  hardening = {
    ProtectSystem = "strict";
    ProtectHome = true;
    PrivateTmp = true;
    PrivateDevices = true;
    NoNewPrivileges = true;
    ProtectKernelTunables = true;
    ProtectKernelModules = true;
    ProtectKernelLogs = true;
    ProtectControlGroups = true;
    ProtectClock = true;
    ProtectHostname = true;
    RestrictAddressFamilies = [ "AF_INET" "AF_INET6" "AF_UNIX" ];
    RestrictNamespaces = true;
    RestrictRealtime = true;
    RestrictSUIDSGID = true;
    LockPersonality = true;
    MemoryDenyWriteExecute = true;
    SystemCallArchitectures = "native";
    CapabilityBoundingSet = "";
    UMask = "0077";
  };
in
{
  environment.systemPackages = [ mediaOps hdt ];

  systemd.tmpfiles.settings."10-media-ops-api" = {
    # Hashes only (service/media_ops/auth.py). root writes it, the service
    # reads it.
    ${tokens}.f = {
      user = "root";
      group = "media-ops";
      mode = "0640";
    };
    ${hdtCredentials}.f = {
      user = "root";
      group = "root";
      mode = "0600";
    };
  };

  # Only the clients' addresses, so pt-docker-cjlarose and the other guests
  # on the bridge never reach the API at all. The tokens are what
  # authenticate a client: a guest could spoof a source address. Matched by
  # address rather than interface name, as on hermes, because the NIC's name
  # follows its PCI slot.
  networking.firewall.extraCommands = ''
    iptables -A nixos-fw -p tcp -s 10.0.0.1 --dport 8470 -j nixos-fw-accept
    iptables -A nixos-fw -p tcp -s 10.0.0.5 --dport 8470 -j nixos-fw-accept
  '';

  systemd.services.media-ops-api = {
    description = "Media request service API";
    wantedBy = [ "multi-user.target" ];
    after = [ "network.target" ];
    # ssh media-hil, for the library and Transmission (ssh_config in
    # configuration.nix).
    path = [ pkgs.openssh ];
    environment = {
      MEDIA_OPS_LISTEN = listen;
      MEDIA_OPS_DB = "/var/lib/media-ops/media-ops.db";
      MEDIA_OPS_TOKENS = tokens;
    };
    unitConfig.RequiresMountsFor = [ "/var/lib/media-ops" "/persistence/secrets" ];
    serviceConfig = {
      ExecStart = "${mediaOps}/bin/media-ops-api";
      User = "media-ops";
      Group = "media-ops";
      Restart = "on-failure";
      RestartSec = 5;
      ReadWritePaths = [ "/var/lib/media-ops" ];
    } // hardening;
  };

  # Picks releases for queued requests and adds them to Transmission
  # (service/media_ops/resolver.py), reaching HDT and TVmaze directly and
  # media-hil over ssh.
  systemd.services.media-ops-resolver = {
    description = "Media request resolver";
    wantedBy = [ "multi-user.target" ];
    after = [ "network-online.target" "media-ops-api.service" ];
    wants = [ "network-online.target" ];
    path = [ pkgs.openssh hdt ];
    environment = {
      MEDIA_OPS_DB = "/var/lib/media-ops/media-ops.db";
      # The session cookie, so the resolver logs in once, not every call.
      HDT_CACHE = "/var/lib/media-ops/hdt";
    };
    unitConfig.RequiresMountsFor = [ "/var/lib/media-ops" "/persistence/secrets" ];
    serviceConfig = {
      ExecStart = "${mediaOps}/bin/media-ops-resolver";
      LoadCredential = "hdt:${hdtCredentials}";
      User = "media-ops";
      Group = "media-ops";
      Restart = "always";
      RestartSec = 30;
      ReadWritePaths = [ "/var/lib/media-ops" ];
    } // hardening;
  };

  # Links finished downloads into the Jellyfin library and queues their
  # Compact versions (service/media_ops/watcher.py), through the librarian
  # on media-hil.
  systemd.services.media-ops-watcher = {
    description = "Media download watcher";
    wantedBy = [ "multi-user.target" ];
    after = [ "network-online.target" "media-ops-api.service" ];
    wants = [ "network-online.target" ];
    path = [ pkgs.openssh ];
    environment.MEDIA_OPS_DB = "/var/lib/media-ops/media-ops.db";
    # The ssh key for media-hil is under /persistence/secrets.
    unitConfig.RequiresMountsFor = [ "/var/lib/media-ops" "/persistence/secrets" ];
    serviceConfig = {
      ExecStart = "${mediaOps}/bin/media-ops-watcher";
      User = "media-ops";
      Group = "media-ops";
      Restart = "always";
      RestartSec = 30;
      ReadWritePaths = [ "/var/lib/media-ops" ];
    } // hardening;
  };
}
