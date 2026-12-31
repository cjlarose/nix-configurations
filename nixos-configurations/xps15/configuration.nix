{ nixpkgs, sharedOverlays, stateVersion, system, additionalPackages, pkgs, config, lib, ... }: {
  imports = [
    ./hardware-configuration.nix
  ];

  # The old Dell XPS 15 laptop, formerly Windows 10 (CJL-99). A GNOME desktop
  # on Wi-Fi, unlike the rest of the fleet.
  networking = {
    hostName = "xps15";
    hostId = "1e1bdd8d";
    # NetworkManager rather than networkd: GNOME's Wi-Fi UI drives it, and it
    # roams between networks without per-network config here.
    networkmanager.enable = true;
    firewall.enable = true;
  };

  time.timeZone = "America/Los_Angeles";

  system.stateVersion = stateVersion;

  # Determinate Nix (imported in default.nix), as on ryzen: flakes and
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

  # QCA6174 Wi-Fi (ath10k) and Intel GPU firmware.
  hardware.enableRedistributableFirmware = true;

  # The GTX 1050 is Pascal: nixpkgs 26.11's default NVIDIA driver (620.x)
  # dropped it, and the legacy_580 driver that still supports it can't
  # runtime-suspend a Pascal GPU, so PRIME offload would hold it powered and
  # drain the battery. Run on the Intel GPU alone: keep every NVIDIA driver
  # off it and remove its PCI functions at boot, which leaves it in D3cold.
  boot.blacklistedKernelModules = [ "nouveau" "nvidia" "nvidia_drm" "nvidia_modeset" ];
  services.udev.extraRules = ''
    ACTION=="add", SUBSYSTEM=="pci", ATTR{vendor}=="0x10de", ATTR{class}=="0x030000", ATTR{power/control}="auto", ATTR{remove}="1"
    ACTION=="add", SUBSYSTEM=="pci", ATTR{vendor}=="0x10de", ATTR{class}=="0x030200", ATTR{power/control}="auto", ATTR{remove}="1"
  '';

  hardware.graphics = {
    enable = true;
    extraPackages = [ pkgs.intel-media-driver ];
  };

  hardware.bluetooth.enable = true;

  # Kaby Lake thermal management. GNOME brings power-profiles-daemon for the
  # power-mode switch.
  services.thermald.enable = true;

  services.fwupd.enable = true;

  # ZFS can't safely back hibernation, so swap is only compressed RAM.
  zramSwap.enable = true;

  services.displayManager.gdm.enable = true;
  services.desktopManager.gnome.enable = true;

  services.printing.enable = true;

  services.pipewire = {
    enable = true;
    pulse.enable = true;
  };

  # Zen, the browser, isn't in nixpkgs, so it comes from Flathub. Installing
  # it from a unit rather than by hand keeps it declared here; once it is
  # installed the unit skips it without contacting Flathub. Updates come from
  # GNOME Software or `flatpak update`.
  services.flatpak.enable = true;
  systemd.services.flatpak-install-zen = {
    description = "Install Zen from Flathub";
    wantedBy = [ "multi-user.target" ];
    wants = [ "network-online.target" ];
    after = [ "network-online.target" ];
    path = [ pkgs.flatpak ];
    serviceConfig = {
      Type = "oneshot";
      # Booted offline: try again once the network is back.
      Restart = "on-failure";
      RestartSec = "1min";
    };
    script = ''
      if flatpak info --system app.zen_browser.zen >/dev/null 2>&1; then
        exit 0
      fi
      flatpak remote-add --system --if-not-exists flathub https://dl.flathub.org/repo/flathub.flatpakrepo
      flatpak install --system --noninteractive flathub app.zen_browser.zen
    '';
  };

  programs._1password.enable = true;
  programs._1password-gui = {
    enable = true;
    # Lets the CLI unlock through the desktop app. Browser-extension unlock
    # doesn't reach it: Zen is a Flatpak, whose sandbox can't run the app's
    # native-messaging host, so the extension signs in on its own.
    polkitPolicyOwners = [ "cjlarose" ];
  };

  fonts.packages = [ pkgs.nerd-fonts.jetbrains-mono ];

  # SSH is key-only, as on ryzen, and open on whatever network the laptop
  # joins: until `tailscale up` has run, the LAN is the only way in.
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
      extraGroups = [ "wheel" "networkmanager" ];
      shell = pkgs.zsh;
      # The GDM login needs a password. Its hash lives on /persistence, written
      # at install time, never in this repo.
      hashedPasswordFile = "/persistence/secrets/cjlarose-password";
      openssh.authorizedKeys.keys = [
        "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGFtA/9w60OssA+Eji+Ygvd1XCJk/zw/uYLdiiaevELu cjlarose"
        "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAILXv1L7zwTqnZJUfqOUVvAe7HI8CoAbVAHBPJhQsohxw cjlarose@ns1010301"
      ];
    };
  };
}
