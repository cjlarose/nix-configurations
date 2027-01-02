{ microvm, ... }: {
  imports = [
    microvm.nixosModules.microvm
    ./configuration.nix
    ./service.nix
  ];

  microvm.hypervisor = "qemu";
  # The guest does the Compact encodes (libx264), so it gets all of the host's
  # 16 threads: an encode takes about as long here as it did on the host. The
  # host runs it in a low-weight slice (mediaops.slice, see
  # ns1010301/configuration.nix), so under contention a long encode yields to
  # interactive work and the other guests. 4 GiB covers a 1080p x264 encode and
  # the service; guest RAM is never returned to the host, which already commits
  # ~45 GiB of its 62 to the other guests.
  microvm.vcpu = 16;
  microvm.mem = 4096;

  microvm.interfaces = [{
    type = "tap";
    id = "vm-media-ops";
    mac = "02:00:00:00:00:06";
  }];

  microvm.storeOnDisk = false;
  microvm.writableStoreOverlay = "/nix/.rw-store";

  microvm.shares = [
    {
      tag = "ro-store";
      source = "/nix/store";
      mountPoint = "/nix/.ro-store";
      proto = "virtiofs";
      readOnly = true;
    }
    {
      tag = "persist-nix-rw-store";
      source = "nix-rw-store";
      mountPoint = "/nix/.rw-store";
      proto = "virtiofs";
    }
    {
      tag = "persist-ssh";
      source = "ssh";
      mountPoint = "/persistence/ssh";
      proto = "virtiofs";
    }
    {
      tag = "persist-tailscale";
      source = "tailscale";
      mountPoint = "/var/lib/tailscale";
      proto = "virtiofs";
    }
    {
      tag = "persist-secrets";
      source = "secrets";
      mountPoint = "/persistence/secrets";
      proto = "virtiofs";
    }
    {
      # The guest root is tmpfs, so without this share /var/lib/nixos (the
      # uid/gid maps) is rebuilt on every boot and users without a pinned id
      # can be renumbered when the set of system users changes, leaving files
      # on the other persistent shares owned by the old numbers. It is in
      # nixpkgs' pathsNeededForBoot, so it mounts in the initrd before users
      # are created.
      tag = "persist-nixos";
      source = "nixos";
      mountPoint = "/var/lib/nixos";
      proto = "virtiofs";
    }
    {
      # The guest root is tmpfs, so without this share /var/log is empty on
      # every boot and the persistent journal only ever holds the current one.
      # Like /var/lib/nixos it is in nixpkgs' pathsNeededForBoot, so it
      # mounts in the initrd.
      tag = "persist-log";
      source = "log";
      mountPoint = "/var/log";
      proto = "virtiofs";
    }
    {
      # The media request service's state (its SQLite database). This is the
      # source of truth for requests, so the host snapshots it daily (sanoid,
      # ns1010301/disk-config.nix).
      tag = "persist-state";
      source = "state";
      mountPoint = "/var/lib/media-ops";
      proto = "virtiofs";
    }
    {
      # Transcode scratch: a source fetched from media-hil and the Compact
      # being written, one encode at a time (a remux is 20-80 GB). A virtiofs
      # share rather than a microvm volume so deleted files return their space
      # to the pool; the dataset's ZFS quota bounds it instead of an image size.
      # Not snapshotted: everything in it can be fetched or re-encoded again.
      tag = "persist-scratch";
      source = "scratch";
      mountPoint = "/var/lib/media-ops-scratch";
      proto = "virtiofs";
    }
  ];
}
