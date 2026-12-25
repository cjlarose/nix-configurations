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

  fileSystems."/var/lib/jellyfin" =
    { device = "tank/jellyfin";
      fsType = "zfs";
    };

  fileSystems."/var/lib/docker" =
    { device = "tank/docker";
      fsType = "zfs";
    };

  fileSystems."/persistence/media" =
    { device = "tank/media";
      fsType = "zfs";
    };

  # nofail: either ESP can be missing (a failed or replaced disk) without
  # stopping boot; GRUB is mirrored onto both.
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
