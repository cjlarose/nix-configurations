{ nixpkgs, sharedOverlays, stateVersion, pce, fr, system, additionalPackages, pkgs, ... }: {
  imports = [
    ./hardware-configuration.nix
  ];

  networking = {
    hostName = "bots";
    hostId = "d202c7d5";
    # AdGuard, so ads don't slow down the FR browser runs. These come
    # ahead of the DHCP-issued resolver (pfSense unbound), which stays as the
    # fallback.
    nameservers = [ "192.168.2.104" ];
    firewall.allowedTCPPorts = [
      80 # nginx
      443 # nginx
    ];
  };

  system.stateVersion = stateVersion;

  nix = {
    extraOptions = ''
      experimental-features = nix-command flakes
    '';
    registry.nixpkgs.flake = nixpkgs;
    nixPath = [ "nixpkgs=${nixpkgs.outPath}" ];
    settings = {
      # Allow the operator to push closures here (push-deploy via
      # `nixos-rebuild --target-host`). cjlarose already has passwordless sudo,
      # so trusting the nix user grants no additional privilege.
      trusted-users = [ "root" "cjlarose" ];
    };
  };

  nixpkgs.overlays = sharedOverlays;

  security.sudo.wheelNeedsPassword = false;

  security.acme = {
    acceptTerms = true;
    defaults.email = "cjlarose@gmail.com";
    certs = {
      "pixelcatsend.toothyshouse.com" = {
        dnsPropagationCheck = false;
        dnsProvider = "digitalocean";
        dnsResolver = "1.1.1.1:53";
        domain = "pixelcatsend.toothyshouse.com";
        environmentFile = "/persistence/acme/digitalocean.secret";
      };
    };
  };

  environment.systemPackages = with pkgs; [
    iotop
    lsof
    tigervnc
    xorg.xauth
    xterm
  ];

  services.zfs.expandOnBoot = "all";

  # PVE VM has `agent: 1`; run the guest agent so `qm shutdown` and clean
  # host-reboot shutdowns reach the guest (otherwise PVE waits on a dead
  # agent channel — the qemu-guest.nix profile only provides virtio drivers).
  services.qemuGuest.enable = true;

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

  services.postgresql = {
    enable = true;
    enableTCPIP = true;
    authentication = ''
      # Allow any user on the local system to connect to any database with
      # any database user name using Unix-domain sockets (the default for local
      # connections).
      #
      # TYPE  DATABASE        USER            ADDRESS                 METHOD
      local   all             all                                     trust

      # Require password authentication when accessing over TCP/IP, all addresses
      #
      # TYPE  DATABASE        USER            ADDRESS                 METHOD
      host    all             all             0.0.0.0/0               scram-sha-256
    '';
    dataDir = "/persistence/postgresql";
  };

  services.nginx = {
    enable = true;
    virtualHosts = {
      "pixelcatsend.toothyshouse.com" = {
        enableACME = true;
        acmeRoot = null;
        forceSSL = true;
        locations."/" = {
          proxyPass = "http://127.0.0.1:3000";
          extraConfig = ''
            proxy_set_header Host $host;
            proxy_set_header X-Real-IP $remote_addr;
            proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
            proxy_set_header X-Forwarded-Proto $scheme;
          '';
        };
      };
    };
  };

  systemd.services."tigervnc-server" = {
    description = "TigerVNC Server";
    wantedBy = [ "multi-user.target" ];
    serviceConfig = {
      StandardError = "journal";
      ExecStart = ''
        ${pkgs.bash}/bin/bash -c '${pkgs.xorg.xauth}/bin/xauth -f ~/.Xauthority source - <<< "add :1 . $(${pkgs.util-linux}/bin/mcookie)" ; \
        trap "exit 0" USR1; \
        (trap "" USR1 && exec ${pkgs.tigervnc}/bin/Xvnc :1 -rfbauth ~/.vnc/passwd -desktop :1 -geometry 1600x1200) & wait ; \
        exit 1'
      '';
      Type = "forking";
      User = "bot";
      Restart = "always";
      RestartSec = "10s";
    };
  };

  systemd.services."pce-discord-bot" = {
    description = "Pixel Cat's End discord bot";
    wantedBy = [ "multi-user.target" ];
    # Give up (leave the unit failed) after 5 restarts within an hour rather
    # than crash-looping indefinitely on a persistent failure like a revoked
    # Discord token. The slow ~10s+runtime cycle never trips systemd's default
    # 5-starts-per-10s limit, so widen the window.
    startLimitIntervalSec = 3600;
    startLimitBurst = 5;
    serviceConfig = {
      StandardInput = "null";
      StandardOutput = "journal";
      StandardError = "journal";
      ExecStart = ''
        ${pkgs.bash}/bin/bash -c 'source ~/.config/pce/.pce-env && \
        exec ${pce.packages.${system}.default}/bin/discord_bot'
      '';
      Type = "exec";
      User = "bot";
      Restart = "always";
      RestartSec = "10s";
    };
  };

  systemd.services."pce-worker" = {
    description = "Pixel Cat's End worker process";
    wantedBy = [ "multi-user.target" ];
    serviceConfig = {
      StandardInput = "null";
      StandardOutput = "journal";
      StandardError = "journal";
      ExecStart = ''
        ${pkgs.bash}/bin/bash -c 'source ~/.config/pce/.pce-env && \
        exec ${pce.packages.${system}.default}/bin/worker'
      '';
      Type = "exec";
      User = "bot";
      Restart = "always";
      RestartSec = "10s";
    };
  };

  systemd.services."pce-id-watcher" = {
    description = "Pixel Cat's End ID watcher process";
    wantedBy = [ "multi-user.target" ];
    serviceConfig = {
      StandardInput = "null";
      StandardOutput = "journal";
      StandardError = "journal";
      ExecStart = ''
        ${pkgs.bash}/bin/bash -c 'source ~/.config/pce/.pce-env && \
        exec ${pce.packages.${system}.default}/bin/watch_cat_ids'
      '';
      Type = "exec";
      User = "bot";
      Restart = "always";
      RestartSec = "10s";
    };
  };

  systemd.timers."pce-shop-dispatcher" = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = [
        "*-*-* 00:05:00 America/New_York"
        "*-*-* 06:05:00 America/New_York"
        "*-*-* 12:05:00 America/New_York"
        "*-*-* 18:05:00 America/New_York"
      ];
      Unit = "pce-shop-dispatcher.service";
    };
  };

  systemd.services."pce-shop-dispatcher" = {
    script = ''
      set -eu

      source ~/.config/pce/.pce-env
      exec ${pce.packages.${system}.default}/bin/enqueue_shop_inventory_snapshot_dispatch_worker
    '';
    serviceConfig = {
      Type = "oneshot";
      User = "bot";
    };
  };

  systemd.services."pce-rails" = {
    description = "Pixel Cat's End Rails server";
    wantedBy = [ "multi-user.target" ];
    serviceConfig = {
      StandardInput = "null";
      StandardOutput = "journal";
      StandardError = "journal";
      PermissionsStartOnly = true;
      RuntimeDirectory = "pce-rails";
      PIDFile = "/run/pce-rails/server.pid";
      ExecStart = ''
        ${pkgs.bash}/bin/bash -c 'source ~/.config/pce/.pce-env && \
        exec ${pce.packages.${system}.default}/bin/rails server --pid /run/pce-rails/server.id'
      '';
      Type = "exec";
      User = "bot";
      Restart = "always";
      RestartSec = "10s";
    };
  };

  systemd.services."cs-discord-bot" = {
    description = "Chicken Smoothie Automation discord bot";
    wantedBy = [ "multi-user.target" ];
    # Give up (leave the unit failed) after 5 restarts within an hour rather
    # than crash-looping indefinitely on a persistent failure like a revoked
    # Discord token. The slow ~10s+runtime cycle never trips systemd's default
    # 5-starts-per-10s limit, so widen the window.
    startLimitIntervalSec = 3600;
    startLimitBurst = 5;
    serviceConfig = {
      StandardInput = "null";
      StandardOutput = "journal";
      StandardError = "journal";
      WorkingDirectory = "${additionalPackages.${system}.cs-automation}/share/chicken-smoothie-automation";
      ExecStart = ''
        ${pkgs.bash}/bin/bash -c 'source ~/.config/cs-automation/.env && \
        exec ${additionalPackages.${system}.cs-automation}/bin/discord_bot'
      '';
      Type = "exec";
      User = "bot";
      Restart = "always";
      RestartSec = "10s";
    };
  };

  systemd.services."cs-worker" = {
    description = "Chicken Smoothie Automation worker process";
    wantedBy = [ "multi-user.target" ];
    serviceConfig = {
      StandardInput = "null";
      StandardOutput = "journal";
      StandardError = "journal";
      WorkingDirectory = "${additionalPackages.${system}.cs-automation}/share/chicken-smoothie-automation";
      ExecStart = ''
        ${pkgs.bash}/bin/bash -c 'source ~/.config/cs-automation/.env && \
        exec ${additionalPackages.${system}.cs-automation}/bin/rake solid_queue:start'
      '';
      Type = "exec";
      User = "bot";
      Restart = "always";
      RestartSec = "10s";
    };
  };

  systemd.services."fr-discord-bot" = {
    description = "FR discord bot";
    wantedBy = [ "multi-user.target" ];
    # Give up (leave the unit failed) after 5 restarts within an hour rather
    # than crash-looping indefinitely on a persistent failure like a revoked
    # Discord token.
    startLimitIntervalSec = 3600;
    startLimitBurst = 5;
    serviceConfig = {
      StandardInput = "null";
      StandardOutput = "journal";
      StandardError = "journal";
      WorkingDirectory = "~";
      ExecStart = ''
        ${pkgs.bash}/bin/bash -c 'source ~/.config/fr/.env && \
        exec ${fr.packages.${system}.default}/bin/discord_bot'
      '';
      Type = "exec";
      User = "bot";
      Restart = "always";
      RestartSec = "10s";
    };
  };

  # Checks hourly; run_if_scheduled starts the daily run once the start hour
  # set through the Discord bot has passed and there hasn't been a run today.
  systemd.timers."fr-dailies" = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = "hourly";
      Unit = "fr-dailies.service";
    };
  };

  systemd.services."fr-dailies" = {
    description = "FR daily run";
    # Chromium runs headful on the TigerVNC display.
    wants = [ "tigervnc-server.service" "network-online.target" ];
    after = [ "tigervnc-server.service" "network-online.target" ];
    script = ''
      set -eu

      source ~/.config/fr/.env
      exec ${fr.packages.${system}.default}/bin/run_if_scheduled
    '';
    serviceConfig = {
      Type = "oneshot";
      User = "bot";
      WorkingDirectory = "~";
      # Bonding every familiar takes several hours; this only stops a hung run.
      TimeoutStartSec = "8h";
    };
  };

  programs.ssh.startAgent = true;

  programs.zsh.enable = true;

  users.mutableUsers = false;

  users.users = {
    cjlarose = {
      uid = 1000;
      isNormalUser = true;
      home = "/home/cjlarose";
      extraGroups = [ "docker" "wheel" ];
      shell = pkgs.zsh;
      openssh.authorizedKeys.keys = [
        "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGFtA/9w60OssA+Eji+Ygvd1XCJk/zw/uYLdiiaevELu cjlarose"
        "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAILXv1L7zwTqnZJUfqOUVvAe7HI8CoAbVAHBPJhQsohxw cjlarose@ns1010301"
      ];
    };

    bot = {
      uid = 1001;
      isNormalUser = true;
      home = "/home/bot";
    };
  };
}
