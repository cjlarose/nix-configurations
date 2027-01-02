{ home-manager, stateVersion, additionalPackages, system, impermanence, disko, determinate, harness-config, ... }: {
  imports = [
    determinate.nixosModules.default
    (import ./disk-config.nix { inherit disko; })
    ./configuration.nix
    ({ pkgs, config, ... }: {
      imports = [
        impermanence.nixosModules.impermanence
        ../../nixos-modules/impermanence-baseline.nix
      ];
      environment.persistence = {
        "/persistence" = {
          hideMounts = true;
          directories = [
            {
              directory = "/var/lib/tailscale";
              user = "root";
              group = "root";
              mode = "0700";
            }
            # Saved Wi-Fi networks and their secrets.
            {
              directory = "/etc/NetworkManager/system-connections";
              user = "root";
              group = "root";
              mode = "0700";
            }
            "/var/lib/NetworkManager"
            "/var/lib/bluetooth"
            # System-wide Flatpak installs (Zen) and the Flathub remote.
            "/var/lib/flatpak"
            # GNOME's per-user account settings (avatar, session choice).
            "/var/lib/AccountsService"
            # Printers added by hand (/etc/cups links here).
            "/var/lib/cups"
            # Thunderbolt devices authorized through GNOME (bolt).
            "/var/lib/boltd"
            # Screen brightness, radios switched off, power mode, and
            # firmware update history across reboots.
            "/var/lib/systemd/backlight"
            "/var/lib/systemd/rfkill"
            "/var/lib/power-profiles-daemon"
            "/var/lib/fwupd"
          ];
        };
      };
    })
    home-manager.nixosModules.home-manager
    {
      home-manager.useGlobalPkgs = true;
      home-manager.useUserPackages = true;
      home-manager.backupFileExtension = "hm-backup";
      home-manager.users.cjlarose = { pkgs, osConfig, ... }: {
        imports = [
          harness-config.homeManagerModules.lavish
          ((import ../../home/cjlarose) {
            inherit system stateVersion additionalPackages;
          })
          ../../home-manager-modules/ghostty.nix
          ../../home-manager-modules/_1password.nix
          # The same agent tooling as ns1010301, minus the Playwright MCP and
          # its chromium closure, with the same layout and conventions.
          ((import ../../home/cjlarose/llm-agents.nix) {
            inherit system additionalPackages;
          })
          ../../home/cjlarose/agent-conventions.nix
        ];
        programs.ghostty.package = pkgs.ghostty;

        # ssh and git signing go through the desktop app's SSH agent, as on
        # the Macs, so this machine holds no private key of its own. The app's
        # Settings > Developer > "Use the SSH agent" is switched on by hand.
        cjlarose._1password = {
          signingKey = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPVpeUiVCUdL3/2xAORyus00XAOrvXukwpOiaZhdHoKs";
          guiPackage = osConfig.programs._1password-gui.package;
        };

        # lavish and the mock-PR review flow, on loopback: the laptop's own
        # browser opens the printed 127.0.0.1 link, so it needs none of
        # ns1010301's nginx, TLS or link-host settings.
        programs.lavish = {
          enable = true;
          disableTelemetry = true;
          claudeCodeSkill.enable = true;
          opencodeSkill.enable = true;
        };
        cjlarose.llmAgents.prFeedback.enable = true;

        # ai-memory as a client of ns1010301's server, so sessions here share
        # its memory. No daemon, wiki or push here; the hooks and MCP entries
        # go to the tailnet vhost with this machine's own API key, which lives
        # in ~/.local/share/ai-memory/auth-token (mode 600), issued on
        # ns1010301 with `ai-memory api-key add --username cjlarose --label
        # xps15`. It must exist before this is activated: opencode refuses to
        # start when its config names a missing file.
        #
        # Same workspace and pinned project as ns1010301, so memory written
        # here and there lands in one place. See ns1010301's aiMemory block for
        # why one project.
        cjlarose.llmAgents.aiMemory = {
          enable = true;
          package = additionalPackages.${system}.ai-memory;
          runServer = false;
          serverUrl = "https://ai-memory.ns1010301.cjlarose.dev";
          workspace = "personal";
          claudeCodeVersion = additionalPackages.${system}.claude-code.version;
          marker = {
            enable = true;
            project = "cjlarose";
          };
          auth.enable = true;
        };
      };
    }
  ];
}
