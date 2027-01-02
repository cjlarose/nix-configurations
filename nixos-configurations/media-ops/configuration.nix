{ pkgs, sharedOverlays, stateVersion, ... }: {
  # Home of the media request service: request, download and Compact-queue
  # state, and the Compact encodes themselves. Transmission, Jellyfin and the
  # library stay on media-hil, which this guest reaches over the tailnet. Its
  # clients (hermes and Claude Code on ns1010301) reach its API
  # (service.nix) on the microvm bridge.

  networking = {
    hostName = "media-ops";
    useNetworkd = true;
    firewall.enable = true;
  };

  systemd.network.enable = true;

  systemd.network.networks."20-lan" = {
    matchConfig.MACAddress = "02:00:00:00:00:06";
    networkConfig = {
      Address = [ "10.0.0.7/24" ];
      Gateway = "10.0.0.1";
      DNS = [ "1.1.1.1" ];
    };
  };

  # media-hil, where Transmission, Jellyfin and the library live, by its
  # tailnet address: tailscale here runs without MagicDNS.
  networking.hosts."100.99.176.27" = [ "media-hil" ];

  # `ssh media-hil <verb> ...` as the service account. On media-hil the key is
  # pinned to a forced command (nixos-configurations/media-hil/librarian.nix);
  # the private key was generated in the guest and never leaves it.
  programs.ssh.knownHosts.media-hil = {
    hostNames = [ "media-hil" "100.99.176.27" ];
    publicKey = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIJ+VGFdXAn+laKyykBuktRkNJXGjDMD2oc2PH5Hy3yR0";
  };
  programs.ssh.extraConfig = ''
    Host media-hil
      User media-ops
      IdentityFile /persistence/secrets/media-hil_ed25519
      IdentitiesOnly yes
      BatchMode yes
  '';

  system.stateVersion = stateVersion;

  nixpkgs.overlays = sharedOverlays;

  # Compressed RAM-backed swap, so a memory spike during an encode is absorbed
  # instead of OOM-killing ffmpeg. zstd backs ~2-3x its real RAM cost.
  zramSwap = {
    enable = true;
    algorithm = "zstd";
    memoryPercent = 50;
  };

  security.sudo.wheelNeedsPassword = false;

  services.openssh = {
    enable = true;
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
    # Its own port, forwarded from the host like the other guests' (41642,
    # 41643, 41645, 41646), so peers outside can reach it directly instead of
    # through a DERP relay.
    port = 41647;
  };

  programs.zsh.enable = true;

  users = {
    mutableUsers = false;
    users.cjlarose = {
      uid = 1000;
      isNormalUser = true;
      extraGroups = [ "wheel" ];
      shell = pkgs.zsh;
      openssh.authorizedKeys.keys = [
        "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGFtA/9w60OssA+Eji+Ygvd1XCJk/zw/uYLdiiaevELu cjlarose"
        "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAILXv1L7zwTqnZJUfqOUVvAe7HI8CoAbVAHBPJhQsohxw cjlarose@ns1010301"
      ];
    };

    # The service account. Its ids are pinned because it owns the state and
    # scratch shares, which outlive the guest's own uid map. 390 is below
    # NixOS's automatic system-id range (999 down to 400) and unused in
    # nixos/modules/misc/ids.nix.
    users.media-ops = {
      uid = 390;
      group = "media-ops";
      isSystemUser = true;
      home = "/var/lib/media-ops";
    };
    groups.media-ops.gid = 390;

    # Runs ffmpeg for the Compact queue (media-ops-encode@, service.nix),
    # apart from the service account: it can read a fetched source and
    # write the encode, and nothing else. Pinned like media-ops because it
    # owns files on the scratch share.
    users.media-ops-encode = {
      uid = 391;
      group = "media-ops-encode";
      isSystemUser = true;
    };
    groups.media-ops-encode.gid = 391;
  };

  systemd.tmpfiles.settings."10-media-ops" = {
    "/var/lib/media-ops".d = {
      user = "media-ops";
      group = "media-ops";
      mode = "0750";
    };
    "/var/lib/media-ops-scratch".d = {
      user = "media-ops";
      group = "media-ops";
      mode = "0750";
    };
    # Fetched sources: the queue writes them, the encode unit reads them.
    # setgid, so a source the queue writes is in the unit's group.
    "/var/lib/media-ops-scratch/in".d = {
      user = "media-ops";
      group = "media-ops-encode";
      mode = "2750";
    };
    # Encodes: the unit writes them, the queue uploads and deletes them.
    # setgid, so what the unit writes stays in media-ops's group.
    "/var/lib/media-ops-scratch/out".d = {
      user = "media-ops-encode";
      group = "media-ops";
      mode = "2770";
    };
  };

  # The Compact queue starts each encode unit itself, and sudo can't work
  # under its NoNewPrivileges, so polkit lets media-ops start
  # media-ops-encode@<job>.service and nothing else.
  security.polkit.enable = true;
  security.polkit.extraConfig = ''
    polkit.addRule(function (action, subject) {
      if (action.id == "org.freedesktop.systemd1.manage-units" &&
          subject.user == "media-ops" &&
          action.lookup("verb") == "start" &&
          /^media-ops-encode@[0-9]+\.service$/.test(action.lookup("unit"))) {
        return polkit.Result.YES;
      }
    });
  '';
}
