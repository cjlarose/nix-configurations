{ disko }: { lib, pkgs, ... }:

let
  # The XPS 15's only internal disk, a Toshiba XG4 1 TB NVMe. by-id so a USB
  # disk plugged in at install time can't take its place in enumeration.
  disk = "/dev/disk/by-id/nvme-THNSN51T02DUK_NVMe_TOSHIBA_1024GB_179S105XTAUT";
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
      # (impermanence), ordered after the pool import (which also prompts for
      # the encryption passphrase) and before the root mount under systemd
      # stage-1.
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
            # A laptop can be lost, so every dataset is encrypted. The
            # passphrase is read from a file only while disko creates the
            # pool; postCreateHook switches it to a prompt at boot.
            encryption = "aes-256-gcm";
            keyformat = "passphrase";
            keylocation = "file:///tmp/secret.key";
          };
          postCreateHook = ''
            zfs set keylocation=prompt tank
          '';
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
