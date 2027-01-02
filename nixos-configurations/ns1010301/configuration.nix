{ nixpkgs, sharedOverlays, stateVersion, system, additionalPackages, pkgs, config, lib, ... }: {
  imports = [
    ./hardware-configuration.nix
    (import ../../nixos-modules/nginx-wait-for-address.nix "100.68.229.121")
  ];

  networking = {
    hostName = "ns1010301";
    hostId = "eae273e3";
    firewall = {
      enable = true;
      interfaces."enp1s0f0" = {
        allowedTCPPorts = [
          8443   # nginx proxy for pt-docker-cjlarose guest
          25565  # minecraft for minecraft-mellowcatfe guest
        ];
        allowedUDPPorts = [
          41642  # tailscale for pt-docker-cjlarose guest
          41643  # tailscale for minecraft-mellowcatfe guest
          41645  # tailscale for hermes guest
          41646  # tailscale for intranet-dns guest
          41647  # tailscale for media-ops guest
        ];
      };
      interfaces."microvm".allowedUDPPorts = [
        67  # DHCP server for microvm bridge (bridge interface only)
      ];
      # lavish-axi's review UI, reachable over tailscale only (never the public
      # path). lavish now binds loopback (127.0.0.1:4387) and is fronted by the
      # TLS-terminating nginx vhost lavish.ns1010301.cjlarose.dev below, so what
      # we open on the tailnet is 443, not 4387 -- the proxy hop to lavish is
      # loopback-internal. Same tailscale-only trade as mosh below. The
      # ai-memory vhost shares this port.
      interfaces."tailscale0".allowedTCPPorts = [ 443 ];
      # mosh sessions, reachable over tailscale only (never the public path).
      # programs.mosh.openFirewall is disabled below so the range isn't opened
      # on every interface.
      interfaces."tailscale0".allowedUDPPortRanges = [
        { from = 60000; to = 61000; }
      ];
    };
    nat = {
      enable = true;
      externalInterface = "enp1s0f0";
      internalInterfaces = [ "microvm" ];
      forwardPorts = [
        {
          destination = "10.0.0.2:41642";
          proto = "udp";
          sourcePort = 41642;
        }
        {
          destination = "10.0.0.2:8443";
          proto = "tcp";
          sourcePort = 8443;
        }
        {
          destination = "10.0.0.3:25565";
          proto = "tcp";
          sourcePort = 25565;
        }
        {
          destination = "10.0.0.3:41643";
          proto = "udp";
          sourcePort = 41643;
        }
        {
          destination = "10.0.0.5:41645";
          proto = "udp";
          sourcePort = 41645;
        }
        {
          destination = "10.0.0.6:41646";
          proto = "udp";
          sourcePort = 41646;
        }
        {
          destination = "10.0.0.7:41647";
          proto = "udp";
          sourcePort = 41647;
        }
      ];
    };
  };

  systemd.network.enable = true;

  # Bridge for microvm guests
  systemd.network.netdevs."10-microvm".netdevConfig = {
    Kind = "bridge";
    Name = "microvm";
  };

  systemd.network.networks."10-microvm" = {
    matchConfig.Name = "microvm";
    networkConfig = {
      DHCPServer = true;
      IPv6SendRA = true;
    };
    addresses = [{
      Address = "10.0.0.1/24";
    }];
  };

  # Attach all VM TAP interfaces to the bridge
  systemd.network.networks."11-microvm" = {
    matchConfig.Name = "vm-*";
    networkConfig.Bridge = "microvm";
  };

  # No ports are forwarded — all guest services are accessed via SSH tunnel:
  # ssh -L 8443:10.0.0.2:8443 -L 9000:10.0.0.2:9000 -L 2376:10.0.0.2:2376 cjlarose@ns1010301.cjlarose.dev

  boot.kernelParams = [ "console=ttyS1,115200" ];
  systemd.services."serial-getty@ttyS1".enable = true;

  system.stateVersion = stateVersion;

  nix = {
    registry.nixpkgs.flake = nixpkgs;
  };

  nixpkgs.overlays = sharedOverlays;

  security.sudo.wheelNeedsPassword = false;

  environment.systemPackages = with pkgs; [
    iotop
    lsof
  ];

  services.openssh = {
    enable = true;
    openFirewall = false;
    settings = {
      PasswordAuthentication = false;
      PermitRootLogin = "no";
    };
    hostKeys = [
      {
        path = "/persistence/ssh/ssh_host_ed25519_key";
        type = "ed25519";
      }
      {
        path = "/persistence/ssh/ssh_host_rsa_key";
        type = "rsa";
        bits = 4096;
      }
    ];
  };

  services.tailscale = {
    enable = true;
    openFirewall = true;
    port = 41641;
  };

  security.acme = {
    acceptTerms = true;
    defaults.email = "cjlarose@gmail.com";
    # DNS-01 for the tailnet-only lavish name. HTTP-01 is impossible here:
    # lavish.ns1010301.cjlarose.dev resolves to this host's 100.x tailnet IP,
    # which LE's HTTP validators can't reach. Uses
    # the fleet's DigitalOcean token (full-zone scope, same one media/hermes use);
    # copied out of nix to /persistence/secrets/digitalocean.secret (root:root
    # 0600) since it must not land world-readable in the /nix/store.
    certs."lavish.ns1010301.cjlarose.dev" = {
      domain = "lavish.ns1010301.cjlarose.dev";
      dnsProvider = "digitalocean";
      dnsResolver = "1.1.1.1:53";
      # 26.11 split the old dnsPropagationCheck in two; the recursive check
      # is off by default, so disabling the authoritative one keeps the
      # previous behaviour.
      dnsAuthoritativePropagationCheck = false;
      environmentFile = "/persistence/secrets/digitalocean.secret";
    };
    # Same DNS-01 setup, for the tailnet-only ai-memory name.
    certs."ai-memory.ns1010301.cjlarose.dev" = {
      domain = "ai-memory.ns1010301.cjlarose.dev";
      dnsProvider = "digitalocean";
      dnsResolver = "1.1.1.1:53";
      dnsAuthoritativePropagationCheck = false;
      environmentFile = "/persistence/secrets/digitalocean.secret";
    };
  };

  services.nginx = {
    enable = true;
    virtualHosts = {
      # TLS front for lavish-axi's review UI. Bound to this host's tailnet IP
      # ONLY (100.68.229.121 = ns1010301.cjlarose.dev) so nginx never listens on
      # the public interface -- belt-and-suspenders on top of the tailscale0-only
      # firewall. Terminates TLS (LE DNS-01 cert
      # above) and reverse-proxies to lavish on loopback. lavish rebinds to
      # 127.0.0.1:4387 (see default.nix). X-Forwarded-Proto + the trust-proxy
      # build patch let lavish's same-origin guard see https; Host carries the
      # name lavish allowlists. proxy_buffering off + cleared Connection keep the
      # /events/:key SSE stream (live reload / feedback) flowing unbuffered.
      "lavish.ns1010301.cjlarose.dev" = {
        listenAddresses = [ "100.68.229.121" ];
        enableACME = true;
        acmeRoot = null; # DNS-01: no HTTP webroot challenge directory
        forceSSL = true;
        basicAuthFile = "/persistence/nginx/lavish.htpasswd";
        locations."/" = {
          proxyPass = "http://127.0.0.1:4387";
          extraConfig = ''
            proxy_http_version 1.1;
            proxy_set_header Host $host;
            proxy_set_header X-Real-IP $remote_addr;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto $scheme;
            proxy_set_header Connection "";
            proxy_buffering off;
            proxy_cache off;
            proxy_read_timeout 3600s;
          '';
        };
      };

      # TLS front for the ai-memory server, so other tailnet machines' agents
      # share its memory. Same shape as lavish: tailnet IP only, DNS-01 cert,
      # proxied to the loopback daemon (cjlarose's home-manager service, port
      # 49380 -- see default.nix). No basic auth: ai-memory requires its own
      # bearer token on every route, and the hooks and MCP clients send one.
      # The Host header is forwarded as-is, and ai-memory allowlists this name.
      # client_max_body_size matches ai-memory's 10 MB limit for hooks and MCP,
      # so a large payload gets ai-memory's answer rather than nginx's 413
      # (only the admin profile import allows more). The read timeout is
      # lavish's, so an idle MCP stream is not cut every few minutes.
      "ai-memory.ns1010301.cjlarose.dev" = {
        listenAddresses = [ "100.68.229.121" ];
        enableACME = true;
        acmeRoot = null; # DNS-01: no HTTP webroot challenge directory
        forceSSL = true;
        locations."/" = {
          proxyPass = "http://127.0.0.1:49380";
          extraConfig = ''
            proxy_http_version 1.1;
            proxy_set_header Host $host;
            proxy_set_header X-Real-IP $remote_addr;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto $scheme;
            proxy_set_header Connection "";
            proxy_buffering off;
            proxy_cache off;
            proxy_read_timeout 3600s;
            client_max_body_size 10m;
          '';
        };
      };
    };
  };

  # nginx binds a fixed tailnet IP (100.68.229.121) and reads its ACME certs
  # off the impermanence-persisted /var/lib/acme bind mount, so order it after
  # tailscaled has started (nginx-wait-for-address, imported above, waits for
  # the address itself) and after the persist mount exists. The per-cert ACME
  # unit likewise needs /var/lib/acme.
  systemd.services.nginx = {
    after = [ "tailscaled.service" ];
    wants = [ "tailscaled.service" ];
    unitConfig.RequiresMountsFor = [ "/var/lib/acme" ];
  };
  systemd.services."acme-lavish.ns1010301.cjlarose.dev".unitConfig.RequiresMountsFor = [ "/var/lib/acme" ];
  systemd.services."acme-ai-memory.ns1010301.cjlarose.dev".unitConfig.RequiresMountsFor = [ "/var/lib/acme" ];

  fileSystems."/var/lib/microvms/pt-docker-cjlarose/acme" = {
    device = "tank/microvms/pt-docker-cjlarose/acme";
    fsType = "zfs";
  };
  fileSystems."/var/lib/microvms/pt-docker-cjlarose/ssh" = {
    device = "tank/microvms/pt-docker-cjlarose/ssh";
    fsType = "zfs";
  };
  fileSystems."/var/lib/microvms/pt-docker-cjlarose/home" = {
    device = "tank/microvms/pt-docker-cjlarose/home";
    fsType = "zfs";
  };
  fileSystems."/var/lib/microvms/pt-docker-cjlarose/secrets" = {
    device = "tank/microvms/pt-docker-cjlarose/secrets";
    fsType = "zfs";
  };
  # Each guest's /var/lib/nixos (its uid/gid maps; see the persist-nixos share in
  # the guest config). These datasets are created by hand, like the guests' other
  # share datasets, and need the same properties: virtiofs shares only work for
  # non-root services with POSIX ACLs and xattrs stored in the dnode.
  #   zfs create -o mountpoint=legacy -o acltype=posix -o xattr=sa \
  #     tank/microvms/<guest>/nixos
  fileSystems."/var/lib/microvms/pt-docker-cjlarose/nixos" = {
    device = "tank/microvms/pt-docker-cjlarose/nixos";
    fsType = "zfs";
  };
  fileSystems."/var/lib/microvms/pt-docker-cjlarose/tailscale" = {
    device = "tank/microvms/pt-docker-cjlarose/tailscale";
    fsType = "zfs";
  };
  fileSystems."/var/lib/microvms/pt-docker-cjlarose/nix-rw-store" = {
    device = "tank/microvms/pt-docker-cjlarose/nix-rw-store";
    fsType = "zfs";
  };
  fileSystems."/var/lib/microvms/minecraft-mellowcatfe/minecraft" = {
    device = "tank/microvms/minecraft-mellowcatfe/minecraft";
    fsType = "zfs";
  };
  fileSystems."/var/lib/microvms/minecraft-mellowcatfe/ssh" = {
    device = "tank/microvms/minecraft-mellowcatfe/ssh";
    fsType = "zfs";
  };
  fileSystems."/var/lib/microvms/minecraft-mellowcatfe/tailscale" = {
    device = "tank/microvms/minecraft-mellowcatfe/tailscale";
    fsType = "zfs";
  };
  fileSystems."/var/lib/microvms/minecraft-mellowcatfe/nix-rw-store" = {
    device = "tank/microvms/minecraft-mellowcatfe/nix-rw-store";
    fsType = "zfs";
  };
  fileSystems."/var/lib/microvms/minecraft-mellowcatfe/home" = {
    device = "tank/microvms/minecraft-mellowcatfe/home";
    fsType = "zfs";
  };
  fileSystems."/var/lib/microvms/minecraft-mellowcatfe/secrets" = {
    device = "tank/microvms/minecraft-mellowcatfe/secrets";
    fsType = "zfs";
  };
  fileSystems."/var/lib/microvms/minecraft-mellowcatfe/nixos" = {
    device = "tank/microvms/minecraft-mellowcatfe/nixos";
    fsType = "zfs";
  };


  fileSystems."/var/lib/microvms/hermes/nix-rw-store" = {
    device = "tank/microvms/hermes/nix-rw-store";
    fsType = "zfs";
  };
  fileSystems."/var/lib/microvms/hermes/ssh" = {
    device = "tank/microvms/hermes/ssh";
    fsType = "zfs";
  };
  fileSystems."/var/lib/microvms/hermes/home" = {
    device = "tank/microvms/hermes/home";
    fsType = "zfs";
  };
  fileSystems."/var/lib/microvms/hermes/tailscale" = {
    device = "tank/microvms/hermes/tailscale";
    fsType = "zfs";
  };
  fileSystems."/var/lib/microvms/hermes/secrets" = {
    device = "tank/microvms/hermes/secrets";
    fsType = "zfs";
  };
  fileSystems."/var/lib/microvms/hermes/nixos" = {
    device = "tank/microvms/hermes/nixos";
    fsType = "zfs";
  };
  fileSystems."/var/lib/microvms/hermes/hermes" = {
    device = "tank/microvms/hermes/hermes";
    fsType = "zfs";
  };
  fileSystems."/var/lib/microvms/hermes/acme" = {
    device = "tank/microvms/hermes/acme";
    fsType = "zfs";
  };

  fileSystems."/var/lib/microvms/intranet-dns/nix-rw-store" = {
    device = "tank/microvms/intranet-dns/nix-rw-store";
    fsType = "zfs";
  };
  fileSystems."/var/lib/microvms/intranet-dns/tailscale" = {
    device = "tank/microvms/intranet-dns/tailscale";
    fsType = "zfs";
  };
  fileSystems."/var/lib/microvms/intranet-dns/secrets" = {
    device = "tank/microvms/intranet-dns/secrets";
    fsType = "zfs";
  };
  fileSystems."/var/lib/microvms/intranet-dns/nixos" = {
    device = "tank/microvms/intranet-dns/nixos";
    fsType = "zfs";
  };

  # media-ops's shares, created like the nixos datasets above under a new
  # parent. Scratch also gets a quota, which is what bounds it (one fetched
  # source and one Compact at a time), and caches only metadata in the ARC:
  # each source is read once, so caching its data would only push the other
  # guests' data out of the host's cache.
  #   zfs create -o canmount=off tank/microvms/media-ops
  #   zfs create -o mountpoint=legacy -o acltype=posix -o xattr=sa \
  #     tank/microvms/media-ops/<share>
  #   zfs set quota=200G primarycache=metadata tank/microvms/media-ops/scratch
  fileSystems."/var/lib/microvms/media-ops/nix-rw-store" = {
    device = "tank/microvms/media-ops/nix-rw-store";
    fsType = "zfs";
  };
  fileSystems."/var/lib/microvms/media-ops/ssh" = {
    device = "tank/microvms/media-ops/ssh";
    fsType = "zfs";
  };
  fileSystems."/var/lib/microvms/media-ops/tailscale" = {
    device = "tank/microvms/media-ops/tailscale";
    fsType = "zfs";
  };
  fileSystems."/var/lib/microvms/media-ops/secrets" = {
    device = "tank/microvms/media-ops/secrets";
    fsType = "zfs";
  };
  fileSystems."/var/lib/microvms/media-ops/nixos" = {
    device = "tank/microvms/media-ops/nixos";
    fsType = "zfs";
  };
  fileSystems."/var/lib/microvms/media-ops/state" = {
    device = "tank/microvms/media-ops/state";
    fsType = "zfs";
  };
  fileSystems."/var/lib/microvms/media-ops/scratch" = {
    device = "tank/microvms/media-ops/scratch";
    fsType = "zfs";
  };

  # Each guest's /var/log (the persist-log share), created like the nixos
  # datasets above:
  #   zfs create -o mountpoint=legacy -o acltype=posix -o xattr=sa \
  #     tank/microvms/<guest>/log
  fileSystems."/var/lib/microvms/pt-docker-cjlarose/log" = {
    device = "tank/microvms/pt-docker-cjlarose/log";
    fsType = "zfs";
  };
  fileSystems."/var/lib/microvms/minecraft-mellowcatfe/log" = {
    device = "tank/microvms/minecraft-mellowcatfe/log";
    fsType = "zfs";
  };
  fileSystems."/var/lib/microvms/hermes/log" = {
    device = "tank/microvms/hermes/log";
    fsType = "zfs";
  };
  fileSystems."/var/lib/microvms/intranet-dns/log" = {
    device = "tank/microvms/intranet-dns/log";
    fsType = "zfs";
  };
  fileSystems."/var/lib/microvms/media-ops/log" = {
    device = "tank/microvms/media-ops/log";
    fsType = "zfs";
  };

  # Docker's block-device image (microvm.volumes "docker/docker.img") for the
  # guests that run Docker. /var/lib/microvms itself is on tank/root, which
  # rolls back on every host boot, so the image must live on a dataset of its
  # own. Same creation command as the share datasets, with /docker.
  fileSystems."/var/lib/microvms/pt-docker-cjlarose/docker" = {
    device = "tank/microvms/pt-docker-cjlarose/docker";
    fsType = "zfs";
  };

  services.restic.backups = {
    minecraft-mellowcatfe = {
      initialize = true;

      timerConfig = {
        OnCalendar = "02:00 America/Los_Angeles";
        Persistent = true;
      };

      environmentFile = "/persistence/restic/minecraft-mellowcatfe/env";
      repositoryFile = "/persistence/restic/minecraft-mellowcatfe/repo";
      passwordFile = "/persistence/restic/minecraft-mellowcatfe/password";

      paths = [
        "/mnt/minecraft-mellowcatfe-backup"
      ];

      pruneOpts = [
        "--keep-daily 30"
      ];

      backupPrepareCommand = ''
        # Clean up stale snapshot from a previous failed run
        ${pkgs.util-linux}/bin/umount /mnt/minecraft-mellowcatfe-backup 2>/dev/null || true
        ${pkgs.zfs}/bin/zfs destroy tank/microvms/minecraft-mellowcatfe/minecraft@restic-backup 2>/dev/null || true

        RCON_PASSWORD=$(${pkgs.gnugrep}/bin/grep -oP 'RCON_PASSWORD=\K.*' /var/lib/microvms/minecraft-mellowcatfe/secrets/minecraft-env)
        ${pkgs.mcrcon}/bin/mcrcon -H 10.0.0.3 -p "$RCON_PASSWORD" "save-all flush" "save-off"
        ${pkgs.zfs}/bin/zfs snapshot tank/microvms/minecraft-mellowcatfe/minecraft@restic-backup
        ${pkgs.coreutils}/bin/mkdir -p /mnt/minecraft-mellowcatfe-backup
        ${pkgs.util-linux}/bin/mount -t zfs tank/microvms/minecraft-mellowcatfe/minecraft@restic-backup /mnt/minecraft-mellowcatfe-backup
      '';

      backupCleanupCommand = ''
        # Always re-enable saves, even if the backup failed
        RCON_PASSWORD=$(${pkgs.gnugrep}/bin/grep -oP 'RCON_PASSWORD=\K.*' /var/lib/microvms/minecraft-mellowcatfe/secrets/minecraft-env)
        ${pkgs.mcrcon}/bin/mcrcon -H 10.0.0.3 -p "$RCON_PASSWORD" "save-on" || true

        ${pkgs.util-linux}/bin/umount /mnt/minecraft-mellowcatfe-backup 2>/dev/null || true
        DAILY_NAME="daily-$(${pkgs.coreutils}/bin/date +%Y-%m-%d)"
        ${pkgs.zfs}/bin/zfs destroy "tank/microvms/minecraft-mellowcatfe/minecraft@$DAILY_NAME" 2>/dev/null || true
        ${pkgs.zfs}/bin/zfs rename tank/microvms/minecraft-mellowcatfe/minecraft@restic-backup "tank/microvms/minecraft-mellowcatfe/minecraft@$DAILY_NAME" 2>/dev/null || true
        ${pkgs.zfs}/bin/zfs list -t snapshot -o name -H -S creation tank/microvms/minecraft-mellowcatfe/minecraft | ${pkgs.coreutils}/bin/tail -n +31 | ${pkgs.findutils}/bin/xargs -r -n 1 ${pkgs.zfs}/bin/zfs destroy
      '';
    };

    # Off-host backup of the hermes microvm guest to Backblaze B2. Runs on the
    # host (not the guest) because (a) only the host can ZFS-snapshot the guest's
    # datasets, and (b) the agent is unprivileged/sandboxed and must not hold B2
    # credentials. We back up two datasets:
    #   - tank/microvms/hermes/hermes  → /var/lib/hermes (the agent's brain:
    #     state.db SQLite memory/transcripts, config.yaml, SOUL.md, skills/,
    #     cron/, workspace/)
    #   - tank/microvms/hermes/secrets → /persistence/secrets (bot token, API
    #     keys, Discord allowlists — encrypted at rest in the restic repo)
    # state.db is SQLite in WAL mode with concurrent writers (Discord gateway +
    # any `hermes chat` CLI lane), so a live file copy could tear a write. A ZFS
    # snapshot is atomic and crash-consistent; SQLite recovers from the WAL on
    # open. Staggered to 02:30 so it doesn't contend with minecraft's 02:00 run
    # (same pool, same B2 upstream). Secrets layout mirrors the other jobs:
    # /persistence/restic/hermes/{env,repo,password}. See the wiki's
    # "Restic Secrets Layout" page for populating them from 1Password.
    hermes = {
      initialize = true;

      timerConfig = {
        OnCalendar = "02:30 America/Los_Angeles";
        Persistent = true;
      };

      environmentFile = "/persistence/restic/hermes/env";
      repositoryFile = "/persistence/restic/hermes/repo";
      passwordFile = "/persistence/restic/hermes/password";

      paths = [
        "/mnt/hermes-backup"
      ];

      pruneOpts = [
        "--keep-daily 7"
        "--keep-weekly 5"
        "--keep-monthly 12"
      ];

      backupPrepareCommand = ''
        # Snapshot both datasets atomically-per-dataset and mount them for restic.
        # Clean up any stale mounts/snapshots from a previous failed run first.
        for ds in hermes secrets; do
          ${pkgs.util-linux}/bin/umount "/mnt/hermes-backup/$ds" 2>/dev/null || true
          ${pkgs.zfs}/bin/zfs destroy "tank/microvms/hermes/$ds@restic-backup" 2>/dev/null || true
          ${pkgs.zfs}/bin/zfs snapshot "tank/microvms/hermes/$ds@restic-backup"
          ${pkgs.coreutils}/bin/mkdir -p "/mnt/hermes-backup/$ds"
          ${pkgs.util-linux}/bin/mount -t zfs "tank/microvms/hermes/$ds@restic-backup" "/mnt/hermes-backup/$ds"
        done
      '';

      backupCleanupCommand = ''
        DAILY_NAME="daily-$(${pkgs.coreutils}/bin/date +%Y-%m-%d)"
        for ds in hermes secrets; do
          ${pkgs.util-linux}/bin/umount "/mnt/hermes-backup/$ds" 2>/dev/null || true
          # Keep the snapshot as a local rolling restore tier (rename to daily-<date>).
          ${pkgs.zfs}/bin/zfs destroy "tank/microvms/hermes/$ds@$DAILY_NAME" 2>/dev/null || true
          ${pkgs.zfs}/bin/zfs rename "tank/microvms/hermes/$ds@restic-backup" "tank/microvms/hermes/$ds@$DAILY_NAME" 2>/dev/null || true
          ${pkgs.zfs}/bin/zfs list -t snapshot -o name -H -S creation "tank/microvms/hermes/$ds" | ${pkgs.coreutils}/bin/tail -n +31 | ${pkgs.findutils}/bin/xargs -r -n 1 ${pkgs.zfs}/bin/zfs destroy
        done
      '';
    };
  };

  # PrivateTmp creates a private mount namespace, which prevents the
  # ZFS snapshot mount in backupPrepareCommand from being visible to
  # the restic backup process in ExecStart.
  systemd.services.restic-backups-minecraft-mellowcatfe.serviceConfig.PrivateTmp = lib.mkForce false;
  systemd.services.restic-backups-hermes.serviceConfig.PrivateTmp = lib.mkForce false;

  services.openiscsi = {
    enable = true;
    name = "iqn.2026-04.dev.cjlarose:ns1010301";
  };

  services.zfs.expandOnBoot = "all";

  # ZFS block cloning (copy_file_range/BRT) deadlocks the txg_sync task when
  # virtiofsd copies through the ZFS-backed microvm shares, wedging the host at
  # boot once VMs start (on any kernel). Disable it (the OpenZFS default) so
  # copy_file_range falls back to a plain copy. Ref openzfs/zfs#16680
  boot.extraModprobeConfig = "options zfs zfs_bclone_enabled=0";

  # media-ops runs long libx264 encodes on 8 vcpus. Its VM and virtiofsd run in
  # a top-level slice with a low CPU weight, so under contention an encode gets
  # 20 shares against 100 each for user.slice (interactive work) and
  # system.slice (the other guests and services); on an idle host the weight
  # changes nothing and it still gets all 8. A weight on the unit itself would
  # only compete inside system-microvm.slice, and would turn on the cpu
  # controller for every service in system.slice. No IOWeight: the NVMe uses the
  # none scheduler with no io.cost, and ZFS writes from its own threads, so it
  # would have no effect. The slice name has no dash because systemd reads a
  # dash as nesting (media-ops.slice would sit inside media.slice). These merge
  # into the drop-ins microvm.nix already writes for each declared VM
  # (overrideStrategy = "asDropin").
  systemd.slices.mediaops.sliceConfig.CPUWeight = 20;
  systemd.services."microvm@media-ops".serviceConfig.Slice = "mediaops.slice";
  systemd.services."microvm-virtiofsd@media-ops".serviceConfig.Slice = "mediaops.slice";

  programs.ssh.startAgent = true;

  # media-hil, where the media skills (installed for cjlarose in default.nix)
  # do their work: transmission-rpc reaches its Transmission RPC over ssh with
  # BatchMode, so the host key is pinned here rather than learned on first
  # connect, and `ssh media-hil` names it the same way in every skill.
  programs.ssh.knownHosts."media-hil" = {
    hostNames = [ "media-hil" "media-hil.cjlarose.dev" "100.99.176.27" ];
    publicKey = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIJ+VGFdXAn+laKyykBuktRkNJXGjDMD2oc2PH5Hy3yR0";
  };
  programs.ssh.extraConfig = ''
    Host media-hil
      HostName media-hil.cjlarose.dev
      User cjlarose
  '';

  programs.zsh.enable = true;

  # mosh for roaming/low-latency interactive sessions over tailscale. Firewall
  # is opened explicitly on tailscale0 above, so keep the module from opening
  # the UDP range on every interface. The package is patched to advertise
  # COLORTERM=truecolor to the session (see packages/mosh) so truecolor works
  # over mosh with no tmux-side config.
  programs.mosh = {
    enable = true;
    openFirewall = false;
    package = additionalPackages.${system}.mosh;
  };

  users = {
    mutableUsers = false;
    users = {
      cjlarose = {
        uid = 1000;
        isNormalUser = true;
        home = "/home/cjlarose";
        extraGroups = [ "wheel" ];
        shell = pkgs.zsh;
        openssh.authorizedKeys.keys = [
          "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGFtA/9w60OssA+Eji+Ygvd1XCJk/zw/uYLdiiaevELu cjlarose"
        ];
        # The ai-memory server runs as this user's home-manager units and
        # other machines reach it over the tailnet, so the user manager has to
        # run whenever the host does: from boot, with nobody logged in. Drop
        # this if ai-memory moves to a system service and nothing else needs it.
        linger = true;
      };
    };
  };
}
