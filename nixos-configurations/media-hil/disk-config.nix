{ disko }: { lib, pkgs, ... }:

let
  # The six 8 TB HGST Ultrastar He8 (HUH721008ALE601) SATA drives, by serial.
  # by-id rather than sdX so a disk enumerating in a different order can't
  # point disko at the wrong one. The attribute names become the partlabels
  # (disk-hdd0-zfs, ...), which is what the pool imports by.
  disks = {
    hdd0 = "/dev/disk/by-id/ata-HGST_HUH721008ALE601_7SHV34KW";
    hdd1 = "/dev/disk/by-id/ata-HGST_HUH721008ALE601_1DH2U7BZ";
    hdd2 = "/dev/disk/by-id/ata-HGST_HUH721008ALE601_2YHGU3LD";
    hdd3 = "/dev/disk/by-id/ata-HGST_HUH721008ALE601_7SJ7YGXW";
    hdd4 = "/dev/disk/by-id/ata-HGST_HUH721008ALE601_2YHA1V2D";
    hdd5 = "/dev/disk/by-id/ata-HGST_HUH721008ALE601_2YHHXPMD";
  };

  # Every disk gets the same layout so the ZFS partitions are the same size.
  # Only hdd0 and hdd1 carry a mounted ESP (see boot.loader.grub.mirroredBoots);
  # the other four are formatted but idle, so any disk can be promoted to a boot
  # disk after a replacement without repartitioning.
  #
  # The mountpoints matter even with enableConfig = false: disko uses them to
  # mount the target during installation, and without them /mnt/boot0 is a bare
  # directory on tank/root that grub-install rejects as "not an EFI partition".
  espMountpoints = {
    hdd0 = "/boot0";
    hdd1 = "/boot1";
  };

  mkDisk = name: device: {
    inherit device;
    type = "disk";
    content = {
      type = "gpt";
      partitions = {
        ESP = {
          type = "EF00";
          size = "1G";
          content = {
            type = "filesystem";
            format = "vfat";
          } // lib.optionalAttrs (espMountpoints ? ${name}) {
            mountpoint = espMountpoints.${name};
            mountOptions = [ "umask=0077" ];
          };
        };
        zfs = {
          size = "100%";
          content = {
            type = "zfs";
            pool = "tank";
          };
        };
      };
    };
  };
in
{
  imports = [
    disko.nixosModules.disko
  ];

  config = {
    boot = {
      # GRUB rather than systemd-boot so the boot files are mirrored onto two
      # disks: these are used drives (~20k power-on hours each at delivery),
      # and systemd-boot installs to a single ESP, so losing that one disk
      # would leave a healthy RAIDZ2 pool unbootable. Removable-media install
      # because the firmware boot entries aren't ours to manage on OVH.
      loader.grub = {
        enable = true;
        efiSupport = true;
        efiInstallAsRemovable = true;
        mirroredBoots = [
          { devices = [ "nodev" ]; path = "/boot0"; }
          { devices = [ "nodev" ]; path = "/boot1"; }
        ];
      };
      # Partlabels are unique per disk (disk-hdd0-zfs ... disk-hdd5-zfs); the
      # pool-wide fs label is not. Same reasoning as ns1010301.
      zfs.devNodes = "/dev/disk/by-partlabel";
      # Don't pass `-f` to the root pool import (the 26.11 default). Safe here:
      # networking.hostId is pinned and this box has no shared-disk peer.
      zfs.forceImportRoot = false;
      # Roll the root dataset back to a pristine snapshot on every boot
      # (impermanence), ordered after the pool import and before the root
      # mount under systemd stage-1.
      initrd.systemd.services.rollback-root = {
        description = "Roll back tank/root to its blank snapshot";
        wantedBy = [ "initrd.target" ];
        after = [ "zfs-import-tank.service" ];
        before = [ "sysroot.mount" ];
        unitConfig.DefaultDependencies = "no";
        serviceConfig.Type = "oneshot";
        path = [ pkgs.zfs ];
        script = ''
          zfs rollback -r tank/root@blank
        '';
      };
    };

    disko = {
      enableConfig = false; # disable setting filesystems.* automatically
      extraRootModules = [ "zfs" ];
      devices = {
        disk = lib.mapAttrs mkDisk disks;

        zpool = {
          tank = {
            type = "zpool";
            mode = "raidz2";
            # 4K-sector drives (512e); ashift 12 regardless of what they report.
            options.ashift = "12";
            rootFsOptions = {
              compression = "lz4";
              atime = "off";
              xattr = "sa";
              acltype = "posixacl";
              canmount = "off";
            };
            datasets = {
              root = {
                type = "zfs_fs";
                mountpoint = "/";
                options.mountpoint = "legacy";
                options.reservation = "4G";
                postCreateHook = "zfs snapshot tank/root@blank";
              };
              nix = {
                type = "zfs_fs";
                mountpoint = "/nix";
                options.mountpoint = "legacy";
              };
              home = {
                type = "zfs_fs";
                mountpoint = "/home";
                options.mountpoint = "legacy";
              };
              persistence = {
                type = "zfs_fs";
                mountpoint = "/persistence";
                options.mountpoint = "legacy";
              };
              # Jellyfin's state (database, metadata, trickplay images). Its
              # own dataset, at the path the media guest had it, so it can be
              # moved across with zfs send/recv and snapshotted on its own.
              jellyfin = {
                type = "zfs_fs";
                mountpoint = "/var/lib/jellyfin";
                options.mountpoint = "legacy";
              };
              docker = {
                type = "zfs_fs";
                mountpoint = "/var/lib/docker";
                options.mountpoint = "legacy";
              };
              # The library and Transmission's downloads. Mounted at the same
              # /persistence/media the media guest saw over virtiofs, so the
              # library's symlinks (which target
              # /persistence/media/transmission-openvpn/data/completed/...),
              # Jellyfin's stored library paths and Transmission's download
              # dir all carry over unchanged. 1M records suit large
              # sequentially-read video files, but recordsize only governs
              # new writes: the library received from the guest keeps its
              # 128K blocks, and only later downloads and transcodes get 1M.
              media = {
                type = "zfs_fs";
                mountpoint = "/persistence/media";
                options.mountpoint = "legacy";
                options.recordsize = "1M";
              };
            };
          };
        };
      };
    };
  };
}
