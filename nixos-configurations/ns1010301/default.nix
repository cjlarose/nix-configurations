{ home-manager, stateVersion, additionalPackages, system, impermanence, disko, determinate, microvm, picktrace-nix-configurations, harness-config, self, ... }: {
  imports = [
    microvm.nixosModules.host
    ({ ... }: {
      microvm.vms."pt-docker-cjlarose" = {
        flake = picktrace-nix-configurations;
      };
      microvm.vms."minecraft-mellowcatfe" = {
        flake = self;
      };
      microvm.vms."intranet-dns" = {
        flake = self;
      };
      microvm.vms."hermes" = {
        flake = self;
      };
      microvm.vms."media-ops" = {
        flake = self;
      };
      microvm.autostart = [ "pt-docker-cjlarose" "minecraft-mellowcatfe" "intranet-dns" "hermes" "media-ops" ];
    })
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
            {
              directory = "/var/cache/restic-backups-minecraft-mellowcatfe";
              user = "root";
              group = "root";
              mode = "0755";
            }
            {
              directory = "/var/lib/acme";
              user = "acme";
              group = "acme";
              mode = "0755";
            }
          ];
        };
      };
    })
    home-manager.nixosModules.home-manager
    {
      home-manager.useGlobalPkgs = true;
      home-manager.useUserPackages = true;
      # dev-tools now manages ~/.config/gh/config.yml via programs.gh, and gh
      # has already written its own default one here; without a backup
      # extension activation hard-fails on "existing file is in the way". The
      # displaced file is pure gh defaults, so nothing is lost. Same setting
      # immich and the darwin host already use.
      home-manager.backupFileExtension = "hm-backup";
      home-manager.users.cjlarose = {
        imports = [
          harness-config.homeManagerModules.lavish
          ((import ../../home/cjlarose) {
            inherit system stateVersion additionalPackages;
          })
          # The LLM-agent tooling is opt-in, and this is the one host that
          # takes it: every other cjlarose host imports the base profile alone.
          ((import ../../home/cjlarose/llm-agents.nix) {
            inherit system additionalPackages;
            # Browser automation for cjlarose's sessions on this host: register
            # the Playwright MCP with Claude Code. llm-agents.nix leaves this off
            # by default so the chromium closure only lands where it's wanted.
            enablePlaywrightMcp = true;
          })
          # hdt, transmission-rpc and media-transcode, the helpers behind the
          # searching-hd-torrents, managing-transmission and transcoding-media
          # skills below.
          ({ pkgs, ... }: {
            home.packages = [
              (pkgs.writers.writePython3Bin "hdt" {
                libraries = with pkgs.python3Packages; [ beautifulsoup4 lxml ];
                flakeIgnore = [ "E501" ];
              } (builtins.readFile ./bin/hdt.py))
              (pkgs.writeShellApplication {
                name = "transmission-rpc";
                runtimeInputs = [ pkgs.openssh pkgs.jq pkgs.coreutils ];
                # The guest-side script is single-quoted on purpose: it
                # expands in the guest, not here.
                excludeShellChecks = [ "SC2016" ];
                text = builtins.readFile ./bin/transmission-rpc.sh;
              })
              (pkgs.writeShellApplication {
                name = "media-transcode";
                runtimeInputs = [ pkgs.openssh pkgs.coreutils pkgs.gnugrep ];
                # ffmpeg is reached by store path rather than PATH: it runs
                # inside systemd-run units, which don't inherit this PATH,
                # and it stays off cjlarose's PATH so nothing runs it
                # unsandboxed by accident.
                runtimeEnv.FFMPEG_BIN = "${pkgs.ffmpeg-headless}/bin";
                # Remote paths are deliberately expanded here, quoted with
                # printf %q for media-hil's shell.
                excludeShellChecks = [ "SC2029" ];
                text = builtins.readFile ./bin/media-transcode.sh;
              })
            ];
          })
        ];
        # ns1010301 is the trial host for the ~/repos + ~/workspaces layout:
        # ~/repos/<owner>/<repo> holds a read-only checkout of each repo's
        # default branch, named for the canonical owner, and all writing
        # happens in per-task ~/workspaces/<task>/ directories holding one
        # linked worktree per repo. Both roots are two levels deep, unlike
        # ~/worktrees/<owner>/<repo>/<worktree>. Scoped here rather than in
        # home/cjlarose (which fans out to every linux host) so the other
        # cjlarose hosts keep the old layout while this is a trial.
        cjlarose.neovim.projectWorkspaces = [ "~/repos" "~/workspaces" ];
        cjlarose.neovim.projectMaxDepth = 2;
        cjlarose.llmAgents.claude.workspaceLayout.enable = true;
        # This host's work is tracked in Linear, so workspaces are keyed to a
        # Linear issue the way picktrace keys its own to Jira. Passed as text,
        # like picktrace's: the shared module has no business knowing which
        # tracker a consumer uses.
        cjlarose.llmAgents.claude.workspaceLayout.extraInstructions = ''
          ## Workspace names must carry the issue ID

          Name a workspace `<ID>-<short-kebab-description>`, where `<ID>` is the
          issue the work is tracked in. Here that is almost always a **Linear issue
          ID** — `CJL-42`. So: `~/workspaces/CJL-42-linear-issue-conventions`.

          Use whichever tracker the work actually lives in. Work in a `picktrace/*`
          repo that is tracked in picktrace's Jira or incident.io takes that key
          instead (`PLAT-1518`, `INC-128`); work that touches a `picktrace/*` repo
          but is tracked in Linear takes the Linear ID. If it is not clear which,
          ask.

          Keep the description short and kebab-cased. It is there to make the
          directory readable at a glance, not to restate the issue title — the ID is
          the durable identifier and the place to look up detail.

          ### When there is no issue

          **Do not create the workspace directory.** Ask the user for the Linear
          issue first, and offer to create one: the Linear tools are available, and
          a `list_issues` search first avoids filing a duplicate.

          Only create an unprefixed workspace if the user, having been asked,
          explicitly confirms they want to work without an issue. Their silence is
          not confirmation, and neither is the absence of an ID in how they
          described the task.

          ### Existing workspaces are grandfathered

          The rule governs creating a workspace. Workspaces that predate it keep
          their names; do not rename them unprompted.
        '';
        # Commit-message conventions, and the GitHub ones separately -- this
        # host does both, but they are independent modules because a commit
        # message is git's artifact and a PR description is GitHub's.
        #
        # No commitExtraInstructions: this host wants the model disclosure the
        # skills already default to. It is picktrace that has to ban it, and
        # only on PR descriptions. The PR description does get the issue link.
        cjlarose.llmAgents.gitConventions.enable = true;
        cjlarose.llmAgents.githubConventions = {
          enable = true;
          pullRequestExtraInstructions = ''
            - Outside `picktrace/*` repos, the **first paragraph** names the Linear
              issue, linked, in one short line:

              ```
              Resolves [CJL-42](https://linear.app/cjlarose/issue/CJL-42).
              ```

              Lead with a word Linear's GitHub integration acts on: `Resolves` (or
              `Fixes`) when merging completes the issue, which closes it on merge;
              `Part of` when the PR is only one step of it, which links without
              closing. The link is `https://linear.app/cjlarose/issue/<ID>`; the
              title slug is optional. Do not restate the issue — the summary
              paragraph comes next.
            - **A PR against a `picktrace/*` repo never references a Linear
              issue** — not the link, not the bare ID, not in the first paragraph or
              anywhere else. Nobody else at picktrace can open those links.
              - If the work is tracked in picktrace's Jira, follow picktrace's own
                form: the first line is the linked Jira issue and nothing else,
                `[PLAT-1234](https://picktrace.atlassian.net/browse/PLAT-1234)`.
              - If it is tracked in Linear, omit the issue reference entirely and
                start with the summary paragraph.
            - For any other repo, ask for the issue before opening the PR, and
              offer to create one in Linear if there is none. Open without the link
              only when the user, having been asked, says this work has no issue.
              The workspace name usually already carries the ID.
          '';
        };
        # Lavish AXI and its agent skills are scoped to this interactive/browser
        # host rather than the shared profile, which also serves headless hosts.
        # Serve its review UI over tailscale with real TLS. lavish speaks only
        # plain HTTP, and the whole .dev TLD is HSTS-preloaded, so a browser
        # force-upgrades any lavish.ns1010301.cjlarose.dev request to https --
        # which a bare http lavish can't answer. So lavish binds loopback ONLY
        # (host = null) and a TLS-terminating nginx vhost on this host's tailscale
        # IP fronts it (see configuration.nix): browser -> nginx :443 (LE DNS-01
        # cert) -> http://127.0.0.1:4387. linkHost both names the printed link
        # and authorizes that name in lavish's DNS-rebinding guard (the Host
        # nginx forwards), so no separate allowedHosts is needed; linkScheme +
        # linkPort make the printed session links the clean https URL with no
        # port (nginx serves 443, the scheme default) -- these need the
        # reverse-proxy support in harness-config's package; port is pinned
        # so nginx's proxy_pass and the loopback bind stay in lockstep. The
        # firewall in configuration.nix now opens 443 on tailscale0 (not 4387) --
        # the public path stays closed.
        programs.lavish = {
          enable = true;
          disableTelemetry = true;
          linkHost = "lavish.ns1010301.cjlarose.dev";
          linkScheme = "https"; # nginx terminates TLS
          linkPort = ""; # omit the port; nginx serves the scheme default (443)
          port = 4387;
          claudeCodeSkill.enable = true;
          opencodeSkill.enable = true;
        };
        # The soliciting-pr-feedback skill and its mock-pr-html renderer, which
        # drive lavish above to review a change as a GitHub PR before it is
        # opened or pushed to. Paired with lavish here because it needs it.
        cjlarose.llmAgents.prFeedback.enable = true;
        # The rebuild-ns1010301 runbook, as a host-scoped agent skill: how to
        # rebuild this host and bring its microvm guests forward without
        # rebooting them, including the cross-repo bump ceremony for a
        # pt-docker-cjlarose change that lands in picktrace/nix-configurations.
        # Host-scoped here rather than in the shared llm-agents module because it
        # hard-codes this host's guests, bridge IPs and attribute paths -- it
        # makes sense on no other host.
        #
        # Delivered to each harness through its own native channel, the same way
        # the llm-agents module's skills are (see install-skill.nix): claude reads
        # ~/.claude/skills, and opencode -- which runs here with Claude Code
        # compatibility disabled -- reads the stock programs.opencode.skills
        # location, ~/.config/opencode/skills/. This host has both agents on, so
        # both writes are unconditional.
        home.file.".claude/skills/rebuild-ns1010301".source =
          ./skills/rebuild-ns1010301;
        programs.opencode.skills.rebuild-ns1010301 = ./skills/rebuild-ns1010301;
        # The media runbooks, scoped here because this is where the agents
        # run; they do their work on media-hil over `ssh media-hil` (alias and
        # pinned host key in configuration.nix).
        # adding-media-to-jellyfin moves finished Transmission downloads into
        # Jellyfin, and transcoding-media makes the extra versions (Compact,
        # Browser) beside them. They began as one transcoding-media skill,
        # which used to ship from the llm-wiki flake until it dropped it in
        # 32b81f4 on the understanding it would land here.
        home.file.".claude/skills/adding-media-to-jellyfin".source =
          ./skills/adding-media-to-jellyfin;
        programs.opencode.skills.adding-media-to-jellyfin = ./skills/adding-media-to-jellyfin;
        home.file.".claude/skills/transcoding-media".source =
          ./skills/transcoding-media;
        programs.opencode.skills.transcoding-media = ./skills/transcoding-media;
        # The front half of the same pipeline, scoped here for the same
        # reason: searching-hd-torrents picks a release on the tracker, and
        # managing-transmission adds it to media-hil's Transmission and
        # waits for it, after which adding-media-to-jellyfin takes over. Their
        # helpers ship on PATH (the inline module in imports above) rather
        # than as scripts inside the skills: hdt needs python with bs4, which
        # this host does not otherwise have.
        home.file.".claude/skills/searching-hd-torrents".source =
          ./skills/searching-hd-torrents;
        programs.opencode.skills.searching-hd-torrents = ./skills/searching-hd-torrents;
        home.file.".claude/skills/managing-transmission".source =
          ./skills/managing-transmission;
        programs.opencode.skills.managing-transmission = ./skills/managing-transmission;
        # ai-memory, cjlarose's session memory. It replaced the legacy
        # Karpathy-style llm-wiki, which is retired (kept at the
        # legacy-karpathy-wiki tag of cjlarose/llm-wiki). Scoped to this host:
        # the marker below only makes sense where the ~/repos + ~/workspaces
        # layout above exists.
        #
        # Nearly everything stays at the module's defaults: loopback bind and
        # upstream's own ~/.local/share/ai-memory data dir. Auth is on, because
        # the server is shared over the tailnet (see allowedHosts below).
        #
        # The one deliberate departure is the port. ai-memory's upstream default
        # bind is 127.0.0.1:49374 -- which is 0xC0DE -- and opencode2 (installed
        # for this host in home/cjlarose) hardcodes that same 0xC0DE as its
        # background-service port for every release channel we track, with no
        # fallback scan when it is taken. So the two race for the port and the
        # loser cannot start. opencode2's is a compile-time constant; ai-memory's
        # is a plain option, so ai-memory is the one that moves.
        cjlarose.llmAgents.aiMemory = {
          enable = true;
          package = additionalPackages.${system}.ai-memory;
          workspace = "personal";
          # Off 0xC0DE (49374) so opencode2's background service can bind it.
          # serverUrl and bind are separate options that must address the same
          # socket (see ai-memory.nix); the MCP url both agents connect to is
          # derived from serverUrl.
          serverUrl = "http://127.0.0.1:49380";
          bind = "127.0.0.1:49380";
          # Decides whether the Interrupt hook event is wired; see the option.
          claudeCodeVersion = additionalPackages.${system}.claude-code.version;
          # One marker at $HOME, pinning every session to a single project.
          #
          # This deliberately drops the per-task-project idea the trial started
          # with (each ~/workspaces/<task>/ its own project, plus default_global
          # recall to read across them). Two things decided it. The read half of
          # that design is delivered only by the MCP tools, and the write half
          # collides with them: for a tokenless MCP client that forwards no
          # session id, the server keeps ONE process-wide "active project"
          # pointer, so concurrent agents in different task dirs can have an
          # unscoped write land in each other's project (upstream's own
          # docs/auto-scope.md). Pinning
          # one project removes that by construction -- there is no other
          # project to resolve to -- and gets the same cross-task read reach
          # that default_global was for, without the pointer machinery.
          #
          # Automatic session-resume survives the change: SessionEnd handoffs
          # are selected by cwd path boundary rather than by project, so
          # starting in ~/workspaces/<task>/ still gets that task's baton.
          #
          # At $HOME rather than ~/workspaces so it is the backstop for every
          # session, including ones started under ~/repos.
          marker = {
            enable = true;
            project = "cjlarose";
          };

          # The wiki is a plain clone of cjlarose/llm-wiki, whose main holds
          # nothing else now that the legacy wiki is retired; ai-memory commits
          # to main. It lives in ai-memory's data dir, not ~/repos, because it
          # is a live store rather than a read-only source checkout. Cloned by
          # hand once; the check unit refuses to start ai-memory without it.
          #
          # Only wiki/ is in git, and not all of it: ai-memory keeps the raw
          # hook logs (wiki/.../log-YYYY-MM.md) out, so captured observations
          # live only on this machine. db/ (derived, rebuildable from the wiki
          # directory), raw/ and logs/ stay local.
          wikiClone = {
            enable = true;
            url = "git@github.com:cjlarose/llm-wiki.git";
          };

          # Nightly push, so the memory survives losing this machine.
          # ai-memory never pushes on its own -- git2::Remote is not constructed
          # anywhere in the tree -- so this is plain git on a timer.
          #
          # The key is named explicitly and must stay passphraseless: a timer
          # firing at 03:30 has no ssh-agent and no unlocked 1Password, and a
          # push that prompts would hang or fail with nothing watching.
          # cjlarose/llm-wiki is a PRIVATE repo, which is a precondition here
          # rather than a detail -- the branch carries captured session content.
          autoPush = {
            enable = true;
            sshKey = "/home/cjlarose/.ssh/id_ed25519";
            onCalendar = "*-*-* 03:30:00";
          };

          # Haiku for session summaries. Without a provider the summary is a
          # ledger -- tool counts by coarse class, and the opening prompt
          # restated under three headings -- which records that a session
          # happened rather than what came out of it.
          #
          # Haiku rather than a larger model because summarising one session is
          # small and bounded (upstream caps it around 6,500 in / 1,000 out),
          # so the cheapest current model is the right fit rather than a
          # compromise. Named explicitly so a provider-side default cannot move
          # the model, and the bill, without a change here.
          #
          # The key is NOT in this file, and must never be: everything nix
          # evaluates lands in the world-readable store. It is read at runtime
          # from the file below, which is created by hand, chmod 600, and not
          # in git -- the same shape as this fleet's other secrets.
          llm = {
            provider = "anthropic";
            model = "claude-haiku-4-5-20251001";
            environmentFile = "/home/cjlarose/.config/ai-memory/env";
          };

          # Shared over the tailnet through the TLS nginx vhost
          # ai-memory.ns1010301.cjlarose.dev (configuration.nix); the daemon
          # itself stays on loopback. Every client, this host's own hooks and
          # MCP entries included, authenticates with its own API key for the
          # root human cjlarose. The root token, the pepper (in the env file
          # above) and the keys are all created by hand; see auth.enable.
          allowedHosts = [ "ai-memory.ns1010301.cjlarose.dev" ];
          auth = {
            enable = true;
            environmentFile = "/home/cjlarose/.config/ai-memory/env";
            rootUsername = "cjlarose";
            # The web UI is reached through nginx over https, and nginx is the
            # peer for every proxied request.
            secureCookie = true;
            trustedProxyCidrs = [ "127.0.0.1/32" "::1/128" ];
          };
        };
      };
    }
  ];
}
