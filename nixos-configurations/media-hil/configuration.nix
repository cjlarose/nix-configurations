{ nixpkgs, sharedOverlays, stateVersion, system, additionalPackages, pkgs, config, lib, ... }: {
  imports = [
    ./hardware-configuration.nix
  ];

  # Kimsufi KS-STOR in OVH Hillsboro, standing in for the media microvm on
  # ns1010301 once that ran out of room (CJL-63). Runs the same Jellyfin and
  # Transmission setup as nixos-configurations/media, on local disks.
  networking = {
    hostName = "media-hil";
    hostId = "1c7589cb";
    useNetworkd = true;
    # Only eno3 is configured (10-wan below). Without this NixOS adds a
    # catch-all DHCP network that also picks up eno4, which has carrier on
    # OVH's segment and would sit in DHCP forever or take a stray route.
    useDHCP = false;
    firewall = {
      enable = true;
      # SSH is tailnet-only, as on ns1010301. Without tailscale the way in is
      # OVH's rescue mode.
      #
      # 443 is tailnet-only too: jellyfin. and transmission.cjlarose.dev
      # resolve to edge-lax's tailnet IP, and edge-lax forwards the TLS stream
      # here over tailscale. Certificates are DNS-01, so nothing needs port 80.
      interfaces."tailscale0".allowedTCPPorts = [ 22 443 ];
    };
  };

  systemd.network.enable = true;

  # IPv4 by DHCP; IPv6 is a static /128 with an on-link gateway outside it,
  # as OVH's own netplan config had it. No router advertisements.
  systemd.network.networks."10-wan" = {
    matchConfig.MACAddress = "ac:1f:6b:65:d6:60";
    networkConfig = {
      DHCP = "ipv4";
      Address = [ "2604:2dc0:200:126d::1/128" ];
      IPv6AcceptRA = false;
    };
    routes = [
      {
        Gateway = "2604:2dc0:200:12ff:ff:ff:ff:ff";
        GatewayOnLink = true;
      }
    ];
  };

  time.timeZone = "America/Los_Angeles";

  system.stateVersion = stateVersion;

  # Determinate Nix (imported in default.nix), as on ns1010301: flakes and
  # nix-command are on by default, and the settings below land in
  # /etc/nix/nix.custom.conf, which its nix.conf includes.
  nix = {
    gc = {
      automatic = true;
      options = "--delete-older-than 14d";
    };
    registry.nixpkgs.flake = nixpkgs;
    nixPath = [ "nixpkgs=${nixpkgs.outPath}" ];
    settings = {
      # Allow the operator to push closures here (push-deploy via
      # `nixos-rebuild --target-host`) rather than build on this Xeon-D.
      # cjlarose already has passwordless sudo, so trusting the nix user grants
      # no additional privilege.
      trusted-users = [ "root" "cjlarose" ];
    };
  };

  nixpkgs.overlays = sharedOverlays;

  security.sudo.wheelNeedsPassword = false;

  # 16 GB of RAM and no swap partition (every disk is in the pool): compressed
  # RAM-backed swap cushions spikes, e.g. a library scan during an encode.
  zramSwap = {
    enable = true;
    algorithm = "zstd";
    memoryPercent = 50;
  };

  boot.tmp.cleanOnBoot = true;

  services.zfs.autoScrub.enable = true;

  # Snapshots of the hand-made state.
  #
  # Not tank/media: at this size its snapshots would pin deleted downloads and
  # transcodes for weeks. That leaves the jellyfin-media/ symlink library
  # inside it without snapshots, as it was on ns1010301. Transmission's
  # torrent list and resume data are under /persistence/transmission, so
  # tank/persistence covers them.
  services.sanoid = {
    enable = true;
    templates.daily-only = {
      autosnap = true;
      autoprune = true;
      hourly = 0;
      daily = 14;
      monthly = 3;
    };
    datasets = {
      "tank/persistence".useTemplate = [ "daily-only" ];
      "tank/jellyfin".useTemplate = [ "daily-only" ];
    };
  };

  environment.systemPackages = with pkgs; [
    iotop
    lsof
    # For the media skills' probes and subtitle remuxes, which read the files
    # in place; full encodes run on ns1010301's faster CPU. System-wide
    # because it runs as the Jellyfin uid.
    ffmpeg
    (writeShellScriptBin "jellyfin-refresh" ''
      set -euo pipefail
      source /persistence/secrets/jellyfin.env
      ${curl}/bin/curl -sf -o /dev/null \
        -X POST "http://localhost:8096/Library/Refresh" \
        -H "Authorization: MediaBrowser Token=\"$JELLYFIN_API_KEY\""
      echo "Library scan triggered"
    '')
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
  };

  # /var/lib/docker is its own ZFS dataset; OpenZFS 2.2+ supports overlayfs on
  # top, which is lighter than docker's zfs driver (a dataset per layer).
  virtualisation.docker.storageDriver = "overlay2";
  systemd.services.docker.unitConfig.RequiresMountsFor = [ "/var/lib/docker" ];

  virtualisation.oci-containers = {
    backend = "docker";
    containers = {
      transmission = {
        image = "haugene/transmission-openvpn:5.4.1";
        environment = {
          OPENVPN_PROVIDER = "PIA";
          OPENVPN_CONFIG = "ca_ontario";
          # Run the Transmission daemon (not OpenVPN, which needs root for
          # NET_ADMIN) as the host's transmission user, in Jellyfin's group.
          # The image's startup chowns the download dirs to PUID:PGID and
          # sets their modes from the umask: 022 gives 755/644, so Jellyfin
          # reads the originals through the group but cannot change or
          # delete what Transmission is seeding -- and neither can ffmpeg,
          # which transcoding-media runs as uid 998.
          PUID = toString config.users.users.transmission.uid;
          PGID = toString config.users.groups.jellyfin.gid;
          TRANSMISSION_UMASK = "022";
          GLOBAL_APPLY_PERMISSIONS = "true";
        };
        environmentFiles = [
          "/persistence/secrets/transmission-openvpn.env"
        ];
        ports = [
          "127.0.0.1:9091:9091"
        ];
        volumes = [
          "/persistence/media/transmission-openvpn/data:/data"
          # Outside /persistence/media, under a directory only the
          # transmission user can enter: the image makes /config
          # group-readable for PGID (Jellyfin's group) on every start, and it
          # holds the PIA credentials.
          "/persistence/transmission/config:/config"
        ];
        extraOptions = [
          "--cap-add=NET_ADMIN"
        ];
      };
    };
  };

  # OpenVPN's --ping-restart teardown exits 0, so a dropped PIA tunnel looks
  # like a clean stop and oci-containers' Restart=on-failure never brings the
  # container back. Carried over from the media guest, where it once left
  # transmission down for over a month.
  systemd.services.docker-transmission = {
    serviceConfig = {
      Restart = lib.mkForce "always";
      RestartSec = 10;
    };
    unitConfig.RequiresMountsFor = [ "/persistence/media" "/persistence/transmission" ];
  };

  systemd.tmpfiles.settings."10-transmission"."/persistence/transmission".d = {
    user = "transmission";
    group = "root";
    mode = "0700";
  };

  services.jellyfin = {
    enable = true;
    # 12.x, for TV episode versions; see packages/default.nix.
    package = additionalPackages.${system}.jellyfin;
    cacheDir = "/var/lib/jellyfin/cache";
  };

  systemd.services.jellyfin.unitConfig.RequiresMountsFor = [
    "/var/lib/jellyfin"
    "/persistence/media"
  ];

  security.acme = {
    acceptTerms = true;
    defaults.email = "cjlarose@gmail.com";
    certs = {
      "transmission.cjlarose.dev" = {
        dnsProvider = "digitalocean";
        dnsResolver = "1.1.1.1:53";
        # 26.11 split the old dnsPropagationCheck in two; the recursive check
        # is off by default, so disabling the authoritative one keeps the
        # previous behaviour.
        dnsAuthoritativePropagationCheck = false;
        domain = "transmission.cjlarose.dev";
        environmentFile = "/persistence/secrets/digitalocean.secret";
      };
      "jellyfin.cjlarose.dev" = {
        dnsProvider = "digitalocean";
        dnsResolver = "1.1.1.1:53";
        dnsAuthoritativePropagationCheck = false;
        domain = "jellyfin.cjlarose.dev";
        environmentFile = "/persistence/secrets/digitalocean.secret";
      };
    };
  };

  services.nginx = {
    enable = true;
    virtualHosts = {
      "transmission.cjlarose.dev" = {
        enableACME = true;
        acmeRoot = null;
        forceSSL = true;
        # Transmission's web UI can add, remove and relocate torrents, so a
        # tailnet peer edge-lax is shared with shouldn't get it for free.
        # Basic auth here rather than Transmission's own RPC auth, so the
        # transmission-rpc helper on 127.0.0.1:9091 still needs no
        # credentials. The file is created by hand, root:nginx 0640, and
        # holds a single sha-512 crypt line; it stays out of the nix store.
        basicAuthFile = "/persistence/secrets/transmission.htpasswd";
        locations."/" = {
          proxyPass = "http://127.0.0.1:9091";
          recommendedProxySettings = true;
        };
      };
      "jellyfin.cjlarose.dev" = {
        enableACME = true;
        acmeRoot = null;
        forceSSL = true;
        locations."/" = {
          proxyPass = "http://127.0.0.1:8096";
          recommendedProxySettings = true;
        };
      };
    };
  };

  programs.zsh.enable = true;

  users = {
    mutableUsers = false;
    users = {
      # Pinned to the media guest's ids so ownership survives the zfs send of
      # the library and Jellyfin's state.
      jellyfin.uid = 998;
      # Transmission's daemon inside the container runs as this uid (PUID
      # above), with Jellyfin's group so the library can read its downloads.
      # The uid nixpkgs reserves for transmission.
      transmission = {
        uid = config.ids.uids.transmission;
        isSystemUser = true;
        group = "jellyfin";
      };
      cjlarose = {
        uid = 1000;
        isNormalUser = true;
        home = "/home/cjlarose";
        extraGroups = [ "wheel" ];
        shell = pkgs.zsh;
        openssh.authorizedKeys.keys = [
          "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGFtA/9w60OssA+Eji+Ygvd1XCJk/zw/uYLdiiaevELu cjlarose"
          "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAILXv1L7zwTqnZJUfqOUVvAe7HI8CoAbVAHBPJhQsohxw cjlarose@ns1010301"
        ];
      };
    };
    groups.jellyfin.gid = 998;
  };
}
