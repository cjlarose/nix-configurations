{ config, lib, pkgs, modulesPath, ... }:

{
  imports =
    [ (modulesPath + "/installer/scan/not-detected.nix")
    ];

  # Kimsufi KS-STOR: Xeon D-1521, onboard AHCI SATA for the six HDDs, Intel
  # X552 10GBASE-T (ixgbe).
  boot.initrd.availableKernelModules = [ "ahci" "xhci_pci" "ehci_pci" "usbhid" "sd_mod" ];
  boot.initrd.kernelModules = [ ];
  boot.kernelModules = [ "kvm-intel" ];
  boot.extraModulePackages = [ ];

  hardware.cpu.intel.updateMicrocode = lib.mkDefault config.hardware.enableRedistributableFirmware;

  fileSystems."/" =
    { device = "tank/root";
      fsType = "zfs";
    };

  fileSystems."/nix" =
    { device = "tank/nix";
      fsType = "zfs";
    };

  fileSystems."/home" =
    { device = "tank/home";
      fsType = "zfs";
    };

  fileSystems."/persistence" =
    { device = "tank/persistence";
      neededForBoot = true;
      fsType = "zfs";
    };

  # nofail on the three service datasets: these mount after the pool import,
  # and if one fails (say a received dataset arrives without
  # mountpoint=legacy, which mount.zfs requires) boot should carry on far
  # enough to bring up tailscale and sshd rather than stop in emergency mode,
  # where the only way back in is OVH rescue. The services that use them
  # carry RequiresMountsFor, so they stay down instead of writing to tank/root.
  fileSystems."/var/lib/jellyfin" =
    { device = "tank/jellyfin";
      fsType = "zfs";
      options = [ "nofail" ];
    };

  fileSystems."/var/lib/docker" =
    { device = "tank/docker";
      fsType = "zfs";
      options = [ "nofail" ];
    };

  fileSystems."/persistence/media" =
    { device = "tank/media";
      fsType = "zfs";
      options = [ "nofail" ];
    };

  # nofail: either ESP can be missing (a failed or replaced disk) without
  # stopping boot; GRUB is mirrored onto both. Deploys are another matter:
  # install-grub writes to both /boot0 and /boot1 and, while one is
  # unmounted, either fails "Failed to install bootloader" (whenever GRUB
  # itself changes) or writes that copy into a bare directory on tank/root.
  # Re-create and mount the missing ESP before the next nixos-rebuild.
  fileSystems."/boot0" =
    { device = "/dev/disk/by-partlabel/disk-hdd0-ESP";
      fsType = "vfat";
      options = [ "nofail" "umask=0077" ];
    };

  fileSystems."/boot1" =
    { device = "/dev/disk/by-partlabel/disk-hdd1-ESP";
      fsType = "vfat";
      options = [ "nofail" "umask=0077" ];
    };

  nixpkgs.hostPlatform = lib.mkDefault "x86_64-linux";
}
