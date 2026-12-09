{ pkgs, config, lib, sharedOverlays, stateVersion, system, additionalPackages, nix-minecraft, home-manager, ... }: {

  imports = [
    home-manager.nixosModules.home-manager
  ];

  networking = {
    hostName = "minecraft-mellowcatfe";
    useNetworkd = true;
    firewall = {
      enable = true;
      allowedTCPPorts = [
        25565 # minecraft
        25575 # rcon
      ];
    };
  };

  systemd.network.enable = true;

  systemd.network.networks."20-lan" = {
    matchConfig.MACAddress = "02:00:00:00:00:02";
    networkConfig = {
      Address = ["10.0.0.3/24"];
      Gateway = "10.0.0.1";
      DNS = ["1.1.1.1"];
    };
  };

  system.stateVersion = stateVersion;

  # Compressed RAM-backed swap — cushions bursty memory spikes into compressed
  # RAM rather than OOM-killing. zstd backs ~2-3x its real RAM cost.
  zramSwap = {
    enable = true;
    algorithm = "zstd";
    memoryPercent = 50;
  };

  # /tmp is a disk-backed block volume (see default.nix), not the RAM tmpfs root.
  # Clear it on boot to keep the tmpfs-style clear-on-reboot semantics (and set
  # the 1777 perms a freshly-formatted /tmp lacks).
  boot.tmp.cleanOnBoot = true;

  nixpkgs.overlays = sharedOverlays ++ [ nix-minecraft.overlays.default ];

  security.sudo.wheelNeedsPassword = false;

  environment.systemPackages = with pkgs; [
    iotop
    lsof
  ];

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
    port = 41643;
  };

  programs.zsh.enable = true;

  services.minecraft-servers = {
    enable = true;
    eula = true;
    environmentFile = "/persistence/secrets/minecraft-env";
    servers.mellowcatfe = {
      enable = true;
      package = pkgs.minecraftServers.fabric-1_20_1;
      symlinks = let modpack = additionalPackages.${system}.minecraft-modpack; in {
        mods = "${modpack}/mods";
      };
      files = let modpack = additionalPackages.${system}.minecraft-modpack; in {
        # builtins.path, not the bare ./server-icon.png: inside a flake the
        # literal resolves into the whole flake's source path, so every
        # commit to this repo changed the server unit and made each switch
        # report microvm@minecraft-mellowcatfe as changed. builtins.path gives
        # the icon a store path of its own, keyed on its contents.
        "server-icon.png" = builtins.path { path = ./server-icon.png; name = "server-icon.png"; };
        "config/aether-common.toml" = "${modpack}/config/aether-common.toml";
        "config/amendments-common.json" = "${modpack}/config/amendments-common.json";
        "config/archers/items_v2.json" = "${modpack}/config/archers/items_v2.json";
        "config/betterendisland-fabric-1_20.toml" = "${modpack}/config/betterendisland-fabric-1_20.toml";
        "config/bewitchment.json" = "${modpack}/config/bewitchment.json";
        "config/biomesoplenty/generation.toml" = "${modpack}/config/biomesoplenty/generation.toml";
        "config/deeperdarker.json5" = "${modpack}/config/deeperdarker.json5";
        "config/DistantHorizons.toml" = "${modpack}/config/DistantHorizons.toml";
        "config/explorerscompass.json" = "${modpack}/config/explorerscompass.json";
        "config/farmersdelight-common.toml" = "${modpack}/config/farmersdelight-common.toml";
        "config/frostiful.json" = "${modpack}/config/frostiful.json";
        "config/goblintraders-entities.toml" = "${modpack}/config/goblintraders-entities.toml";
        "config/lootr.json" = "${modpack}/config/lootr.json";
        "config/magnumtorch-server.toml" = "${modpack}/config/magnumtorch-server.toml";
        "config/mysticsbiomes-common.json" = "${modpack}/config/mysticsbiomes-common.json";
        "config/origins_server.json" = "${modpack}/config/origins_server.json";
        "config/paladins/items_v5.json" = "${modpack}/config/paladins/items_v5.json";
        "config/perfectplushie-loot.toml" = "${modpack}/config/perfectplushie-loot.toml";
        "config/plushie_buddies.json" = "${modpack}/config/plushie_buddies.json";
        "config/rogues/items_v2.json" = "${modpack}/config/rogues/items_v2.json";
        "config/rpg_series/loot_v2.json" = "${modpack}/config/rpg_series/loot_v2.json";
        "config/scorchful.json" = "${modpack}/config/scorchful.json";
        "config/supplementaries-common.json" = "${modpack}/config/supplementaries-common.json";
        "config/ubesdelight.json" = "${modpack}/config/ubesdelight.json";
        "config/universal-graves/config.json" = "${modpack}/config/universal-graves/config.json";
        "config/waystones-common.toml" = "${modpack}/config/waystones-common.toml";
        "config/wizards/items_v4.json" = "${modpack}/config/wizards/items_v4.json";
      };
      serverProperties = {
        server-port = 25565;
        difficulty = "hard";
        gamemode = "survival";
        motd = "\\u00a7kO\\u00a7r IT IS BED O'CLOCK \\u00a7kO\\u00a7r\\n\\u00a7kO\\u00a7r YOU BEST BE SLEEPING \\u00a7kO";
        white-list = true;
        view-distance = 6;
        spawn-protection = 0;
        max-tick-time = -1;
        enable-rcon = true;
        "rcon.port" = 25575;
        "rcon.password" = "@RCON_PASSWORD@";
      };
      whitelist = {
        "360NoScopeSWAG" = "6c6fc1f9-055e-4865-9527-bf65f3424b31";
        "366_TKM" = "00056bf3-a18b-46d9-aa0e-6134be60968c";
        Drakladow = "b522eab1-ec39-4e85-ad79-80222c5ec7a6";
        HotdogJesus = "c3228821-c579-4a84-90b2-fc6915f6f3ad";
        HyoNereus = "35c8231f-f26d-450a-aaeb-aca2c4035af2";
        itisover9k = "0b04229f-2f6f-4a45-a2ea-0de0dbf2e7bc";
        k055 = "77481ba6-4e06-43d0-8bfb-3c8e1538a52a";
        linnbunni = "13e3d020-8035-4899-af20-4de5630f812c";
        MellowTheButler = "5f6dde40-c8dc-46c3-93ac-01f18183a175";
        Obelisk69 = "2c2d34ef-b368-4934-925e-ed4d55db3eb1";
        OliverKween = "83834820-d8dc-4c17-b970-072d287b5f19";
        StrawberryBloons = "8480183e-52b2-43e7-8beb-2fa50836099e";
        TheFreinder = "8cefc33b-0d9e-4fed-b22b-62bc3e8f0a71";
        TheKingOEmeralds = "fcdbe0c6-43e2-45c5-839e-293cd894c8bf";
      };
      operators = {
        "360NoScopeSWAG" = {
          uuid = "6c6fc1f9-055e-4865-9527-bf65f3424b31";
          level = 4;
          bypassesPlayerLimit = false;
        };
        MellowTheButler = {
          uuid = "5f6dde40-c8dc-46c3-93ac-01f18183a175";
          level = 4;
          bypassesPlayerLimit = false;
        };
      };
    };
  };

  users = {
    mutableUsers = false;
    users = {
      minecraft = {
        uid = 900;
      };
      cjlarose = {
        uid = 1000;
        isNormalUser = true;
        home = "/home/cjlarose";
        extraGroups = [ "wheel" "minecraft" ];
        shell = pkgs.zsh;
        openssh.authorizedKeys.keys = [
          "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGFtA/9w60OssA+Eji+Ygvd1XCJk/zw/uYLdiiaevELu cjlarose"
          "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAILXv1L7zwTqnZJUfqOUVvAe7HI8CoAbVAHBPJhQsohxw cjlarose@ns1010301"
        ];
      };
    };
    groups = {
      minecraft = {
        gid = 900;
      };
    };
  };

  home-manager.useGlobalPkgs = true;
  home-manager.useUserPackages = true;
  home-manager.users.cjlarose = (import ../../home/cjlarose) {
    inherit system stateVersion additionalPackages;
  };
}
