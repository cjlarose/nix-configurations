{ config, lib, pkgs, modulesPath, ... }:

{
  imports =
    [ (modulesPath + "/installer/scan/not-detected.nix")
    ];

  # The old TrueNAS CORE desktop (CJL-76): Ryzen 7 3700X on an ASUS Prime
  # X570-P, 32 GB non-ECC DDR4. Module list from nixos-generate-config on the
  # NixOS 26.11 installer.
  boot.initrd.availableKernelModules = [ "nvme" "xhci_pci" "ahci" "usb_storage" "usbhid" "sd_mod" "sr_mod" ];
  boot.initrd.kernelModules = [ ];
  boot.kernelModules = [ "kvm-amd" ];
  boot.extraModulePackages = [ ];

  hardware.cpu.amd.updateMicrocode = lib.mkDefault config.hardware.enableRedistributableFirmware;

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

  fileSystems."/boot" =
    { device = "/dev/disk/by-partlabel/disk-nvme0-ESP";
      fsType = "vfat";
      options = [ "umask=0077" ];
    };

  nixpkgs.hostPlatform = lib.mkDefault "x86_64-linux";
}
