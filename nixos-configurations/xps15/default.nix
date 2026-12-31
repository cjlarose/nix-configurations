{ home-manager, stateVersion, additionalPackages, system, impermanence, disko, determinate, ... }: {
  imports = [
    determinate.nixosModules.default
    (import ./disk-config.nix { inherit disko; })
    ./configuration.nix
    ({ pkgs, config, ... }: {
      imports = [
        impermanence.nixosModules.impermanence
        ../../nixos-modules/impermanence-baseline.nix
      ];
      environment.persistence = {
        "/persistence" = {
          hideMounts = true;
          directories = [
            {
              directory = "/var/lib/tailscale";
              user = "root";
              group = "root";
              mode = "0700";
            }
            # Saved Wi-Fi networks and their secrets.
            {
              directory = "/etc/NetworkManager/system-connections";
              user = "root";
              group = "root";
              mode = "0700";
            }
            "/var/lib/NetworkManager"
            "/var/lib/bluetooth"
            # System-wide Flatpak installs (Zen) and the Flathub remote.
            "/var/lib/flatpak"
            # GNOME's per-user account settings (avatar, session choice).
            "/var/lib/AccountsService"
            # Printers added by hand (/etc/cups links here).
            "/var/lib/cups"
            # Thunderbolt devices authorized through GNOME (bolt).
            "/var/lib/boltd"
            # Screen brightness, radios switched off, power mode, and
            # firmware update history across reboots.
            "/var/lib/systemd/backlight"
            "/var/lib/systemd/rfkill"
            "/var/lib/power-profiles-daemon"
            "/var/lib/fwupd"
          ];
        };
      };
    })
    home-manager.nixosModules.home-manager
    {
      home-manager.useGlobalPkgs = true;
      home-manager.useUserPackages = true;
      home-manager.backupFileExtension = "hm-backup";
      home-manager.users.cjlarose = { pkgs, ... }: {
        imports = [
          ((import ../../home/cjlarose) {
            inherit system stateVersion additionalPackages;
          })
          ../../home-manager-modules/ghostty.nix
        ];
        programs.ghostty.package = pkgs.ghostty;
      };
    }
  ];
}
