{ nixpkgs, sharedOverlays, stateVersion, system, additionalPackages, pkgs, config, lib, ... }: {
  imports = [
    ./hardware-configuration.nix
  ];

  # The old TrueNAS CORE desktop ("truenas"), on the home LAN behind the
  # TinyPilot (CJL-76). No role yet: for now it only needs to be reachable over
  # SSH.
  networking = {
    hostName = "ryzen";
    hostId = "9a7bf220";
    useNetworkd = true;
    # Only the onboard NIC is configured (10-lan below). The dual-port card
    # (enp6s0f0/f1) has no cable.
    useDHCP = false;
    firewall.enable = true;
  };

  systemd.network.enable = true;

  systemd.network.networks."10-lan" = {
    matchConfig.MACAddress = "04:d9:f5:1f:22:4d";
    networkConfig.DHCP = "ipv4";
  };

  # Wake-on-LAN on the onboard NIC (CJL-80); the BIOS side is "Power On By
  # PCI-E". Not networking.interfaces.<name>.wakeOnLan: under networkd it
  # emits a .link matching `name` (not `Name`) on the post-rename interface
  # name, which nothing has when .link files are applied. A .link replaces
  # 99-default.link for the device it matches, so carry its naming policy.
  systemd.network.links."10-lan" = {
    matchConfig.MACAddress = "04:d9:f5:1f:22:4d";
    linkConfig = {
      NamePolicy = "keep kernel database onboard slot path";
      AlternativeNamesPolicy = "database onboard slot path mac";
      MACAddressPolicy = "persistent";
      WakeOnLan = "magic";
    };
  };

  time.timeZone = "America/Los_Angeles";

  system.stateVersion = stateVersion;

  # Determinate Nix (imported in default.nix), as on media-hil: flakes and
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
      # Allow push-deploys (`nixos-rebuild --target-host`). cjlarose already
      # has passwordless sudo, so trusting the nix user grants nothing more.
      trusted-users = [ "root" "cjlarose" ];
    };
  };

  nixpkgs.overlays = sharedOverlays;

  security.sudo.wheelNeedsPassword = false;

  boot.tmp.cleanOnBoot = true;

  services.zfs.autoScrub.enable = true;

  # SSH is open on the home LAN, key-only, unlike media-hil's tailnet-only
  # SSH: this box isn't on the tailnet until someone runs `tailscale up`, and
  # until then the LAN (through the picktrace MacBook) is the only way in.
  services.openssh = {
    enable = true;
    openFirewall = true;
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

  programs.zsh.enable = true;

  users = {
    mutableUsers = false;
    users.cjlarose = {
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
}
