{
  nixpkgs-26-05,
  nixpkgs-26-11,
  sharedOverlays,
  additionalPackages,
  home-manager-26-05,
  home-manager-26-11,
  fr,
  pce,
  impermanence,
  disko,
  determinate,
  nix-minecraft,
  microvm,
  hermes-agent,
  picktrace-nix-configurations,
  cjlarose-llm-wiki,
  cjlarose-home-manager-modules,
  harness-config,
  self,
  ...
}:
let
  ghosttyTerminfoModule = import ../nixos-modules/ghostty-terminfo.nix;
  allowUnfreeModule = import ../nixos-modules/allow-unfree.nix;
  hosts = {
    "bots" = nixpkgs-26-05.lib.nixosSystem {
      system = "x86_64-linux";
      specialArgs = {
        inherit sharedOverlays additionalPackages pce fr impermanence disko;
        nixpkgs = nixpkgs-26-05;
        home-manager = home-manager-26-05;
        stateVersion = "23.11";
        system = "x86_64-linux";
      };
      modules = [ ./bots ];
    };
    "cache" = nixpkgs-26-05.lib.nixosSystem {
      system = "x86_64-linux";
      specialArgs = {
        inherit sharedOverlays additionalPackages impermanence disko;
        nixpkgs = nixpkgs-26-05;
        home-manager = home-manager-26-05;
        stateVersion = "24.05";
        system = "x86_64-linux";
      };
      modules = [ ./cache ];
    };
    "edge-lax" = nixpkgs-26-05.lib.nixosSystem {
      system = "x86_64-linux";
      specialArgs = {
        inherit sharedOverlays additionalPackages impermanence disko;
        nixpkgs = nixpkgs-26-05;
        home-manager = home-manager-26-05;
        stateVersion = "25.11";
        system = "x86_64-linux";
        intranetHosts = additionalPackages."x86_64-linux".intranetHosts;
      };
      modules = [ ./edge-lax ];
    };
    "dns" = nixpkgs-26-05.lib.nixosSystem {
      system = "x86_64-linux";
      specialArgs = {
        inherit sharedOverlays additionalPackages impermanence disko self;
        nixpkgs = nixpkgs-26-05;
        home-manager = home-manager-26-05;
        stateVersion = "23.11";
        system = "x86_64-linux";
      };
      modules = [ ./dns ];
    };
    "immich" = nixpkgs-26-11.lib.nixosSystem {
      system = "x86_64-linux";
      specialArgs = {
        inherit sharedOverlays additionalPackages impermanence disko;
        nixpkgs = nixpkgs-26-11;
        home-manager = home-manager-26-11;
        stateVersion = "24.11";
        system = "x86_64-linux";
      };
      modules = [ ./immich ];
    };
    "media-hil" = nixpkgs-26-11.lib.nixosSystem {
      system = "x86_64-linux";
      specialArgs = {
        inherit sharedOverlays additionalPackages impermanence disko determinate;
        nixpkgs = nixpkgs-26-11;
        home-manager = home-manager-26-11;
        stateVersion = "26.11";
        system = "x86_64-linux";
      };
      modules = [ ./media-hil ];
    };
    "ryzen" = nixpkgs-26-11.lib.nixosSystem {
      system = "x86_64-linux";
      specialArgs = {
        inherit sharedOverlays additionalPackages impermanence disko determinate;
        nixpkgs = nixpkgs-26-11;
        home-manager = home-manager-26-11;
        stateVersion = "26.11";
        system = "x86_64-linux";
      };
      modules = [ ./ryzen ];
    };
    "xps15" = nixpkgs-26-11.lib.nixosSystem {
      system = "x86_64-linux";
      specialArgs = {
        inherit sharedOverlays additionalPackages impermanence disko determinate;
        nixpkgs = nixpkgs-26-11;
        home-manager = home-manager-26-11;
        stateVersion = "26.11";
        system = "x86_64-linux";
      };
      modules = [ ./xps15 ];
    };
    "intranet-dns" = nixpkgs-26-05.lib.nixosSystem {
      system = "x86_64-linux";
      specialArgs = {
        inherit sharedOverlays additionalPackages microvm;
        home-manager = home-manager-26-05;
        stateVersion = "26.05";
        system = "x86_64-linux";
      };
      modules = [ ./intranet-dns ];
    };
    "hermes" = nixpkgs-26-05.lib.nixosSystem {
      system = "x86_64-linux";
      specialArgs = {
        inherit sharedOverlays additionalPackages microvm hermes-agent;
        home-manager = home-manager-26-05;
        stateVersion = "25.11";
        system = "x86_64-linux";
      };
      modules = [ ./hermes ];
    };
    "media-ops" = nixpkgs-26-05.lib.nixosSystem {
      system = "x86_64-linux";
      specialArgs = {
        inherit sharedOverlays additionalPackages microvm;
        home-manager = home-manager-26-05;
        stateVersion = "26.05";
        system = "x86_64-linux";
      };
      modules = [ ./media-ops ];
    };
    "splitpro" = nixpkgs-26-05.lib.nixosSystem {
      system = "x86_64-linux";
      specialArgs = {
        inherit sharedOverlays additionalPackages impermanence disko;
        nixpkgs = nixpkgs-26-05;
        home-manager = home-manager-26-05;
        stateVersion = "24.11";
        system = "x86_64-linux";
      };
      modules = [ ./splitpro ];
    };
    "ns1010301" = nixpkgs-26-11.lib.nixosSystem {
      system = "x86_64-linux";
      specialArgs = {
        inherit sharedOverlays additionalPackages impermanence disko determinate nix-minecraft microvm picktrace-nix-configurations cjlarose-llm-wiki cjlarose-home-manager-modules harness-config self;
        nixpkgs = nixpkgs-26-11;
        home-manager = home-manager-26-11;
        stateVersion = "25.11";
        system = "x86_64-linux";
      };
      modules = [ ./ns1010301 ];
    };
    "minecraft-mellowcatfe" = nixpkgs-26-05.lib.nixosSystem {
      system = "x86_64-linux";
      specialArgs = {
        inherit sharedOverlays additionalPackages nix-minecraft microvm;
        home-manager = home-manager-26-05;
        stateVersion = "25.11";
        system = "x86_64-linux";
      };
      modules = [ ./minecraft-mellowcatfe ];
    };
  };
in
  builtins.mapAttrs (_: host: host.extendModules {
    modules = [ ghosttyTerminfoModule allowUnfreeModule ];
    specialArgs = { inherit additionalPackages; };
  }) hosts
