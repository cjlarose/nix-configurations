{ microvm, nix-minecraft, ... }: {
  imports = [
    microvm.nixosModules.microvm
    nix-minecraft.nixosModules.minecraft-servers
    ./configuration.nix
  ];

  microvm.hypervisor = "qemu";
  microvm.vcpu = 6;
  microvm.mem = 25600;

  microvm.interfaces = [{
    type = "tap";
    id = "vm-mc-mellow";
    mac = "02:00:00:00:00:02";
  }];

  microvm.storeOnDisk = false;
  microvm.writableStoreOverlay = "/nix/.rw-store";

  # Disk-backed /tmp so nix build scratch spills to disk instead of the
  # RAM-backed tmpfs root. Sparse image: costs only what's used.
  microvm.volumes = [{
    image = "tmp.img";
    mountPoint = "/tmp";
    size = 32768; # 32 GiB
    fsType = "ext4";
    label = "tmp";
  }];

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
      tag = "persist-minecraft";
      source = "minecraft";
      mountPoint = "/srv/minecraft";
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
  ];
}
