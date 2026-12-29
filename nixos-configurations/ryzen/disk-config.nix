{ disko }: { lib, pkgs, ... }:

let
  # The WD SN550 500 GB NVMe that held TrueNAS's boot pool (healthy: no media
  # errors, 0% used). by-id so a change in enumeration order can't point disko
  # at another disk. The box's other disks -- a Sabrent Rocket 4.0 1 TB NVMe
  # with media errors and two 4 TB WD Reds -- are left out until the box has a
  # role; disko never touches a disk it isn't given.
  disk = "/dev/disk/by-id/nvme-WDC_WDS500G2B0C-00PXH0_201076800815";
in
{
  imports = [
    disko.nixosModules.disko
  ];

  config = {
    boot = {
      loader.systemd-boot.enable = true;
      loader.efi.canTouchEfiVariables = true;
      zfs.devNodes = "/dev/disk/by-partlabel";
      # Don't force-import the root pool on hostid mismatch. networking.hostId
      # is pinned and this box has no shared-disk peer.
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
        disk.nvme0 = {
          device = disk;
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
                  mountpoint = "/boot";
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

        zpool.tank = {
          type = "zpool";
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
          };
        };
      };
    };
  };
}
