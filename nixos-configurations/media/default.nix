{ microvm, ... }: {
  imports = [
    microvm.nixosModules.microvm
    ./configuration.nix
  ];

  microvm.hypervisor = "qemu";
  microvm.vcpu = 4;
  microvm.mem = 4096;

  microvm.interfaces = [{
    type = "tap";
    id = "vm-media";
    mac = "02:00:00:00:00:03";
  }];

  microvm.storeOnDisk = false;
  microvm.writableStoreOverlay = "/nix/.rw-store";

  microvm.volumes = [
    {
      # On its own dataset, tank/microvms/<guest>/docker, which the host mounts
      # at docker/. The guest state directory itself is on the host's rolled-back
      # root, so an image there was recreated empty on every host boot.
      image = "docker/docker.img";
      mountPoint = "/var/lib/docker";
      size = 65536; # 64 GiB
      fsType = "xfs";
      label = "docker";
    }
    # Disk-backed /tmp so nix build scratch spills to disk instead of the
    # RAM-backed tmpfs root. Sparse image: costs only what's used.
    {
      image = "tmp.img";
      mountPoint = "/tmp";
      size = 32768; # 32 GiB
      fsType = "ext4";
      label = "tmp";
    }
  ];

  microvm.shares = [
    {
      tag = "ro-store";
      source = "/nix/store";
      mountPoint = "/nix/.ro-store";
      proto = "virtiofs";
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
      tag = "persist-home";
      source = "home";
      mountPoint = "/home";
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
      #
      # This is media's 10th virtiofs share. It needs microvm.nix at or past
      # 829896250, which sizes supervisord's event buffer to the share count;
      # before that the default of 10 dropped one of the 11 startup events and
      # microvm-virtiofsd@media never became ready.
      tag = "persist-nixos";
      source = "nixos";
      mountPoint = "/var/lib/nixos";
      proto = "virtiofs";
    }
    {
      tag = "persist-acme";
      source = "acme";
      mountPoint = "/var/lib/acme";
      proto = "virtiofs";
    }
    {
      tag = "persist-jellyfin";
      source = "jellyfin";
      mountPoint = "/var/lib/jellyfin";
      proto = "virtiofs";
    }
    {
      tag = "persist-media";
      source = "media";
      mountPoint = "/persistence/media";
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
  ];
}
