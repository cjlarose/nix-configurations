# ai-memory (akitaonrails/ai-memory) -- local-first session memory for coding
# agents, wired declaratively for BOTH harnesses.
#
# Its wiki can be given a git remote, and with it a backup, in one of two ways:
# `wikiClone` (a plain clone of a repo that holds only the wiki) or
# `wikiWorktree` (an orphan branch of some other repo). See those options.
#
# Sessions are scoped to ONE project, pinned by a marker at $HOME. ai-memory
# resolves a project from the session's cwd, and the MCP tools resolve an
# omitted scope through an "active project" pointer. The plain HTTP MCP
# entries here forward no session id, so concurrent sessions of one identity
# share one such pointer, with or without auth; one project means there is
# nothing for them to disagree about. See the `marker.project` option for what
# that costs.
#
# Split into its own file rather than folded into default.nix, like
# git-conventions.nix and github-conventions.nix: it owns a systemd user
# service, two harnesses' hook wiring and three generated config files, which is
# more than a `*.package` option's worth of surface. It is auto-imported from
# default.nix's `imports`, so a consumer needs only the enable.
#
# ============================================================================
# Why the hooks are rendered in a build sandbox rather than installed
# ============================================================================
#
# Upstream's documented install is imperative:
#
#     ai-memory install-hooks --agent claude-code --apply
#     ai-memory install-hooks --agent opencode    --apply
#
# Neither can run against this home. `--apply` for claude-code merges into
# ~/.claude/settings.json, which is a symlink into the read-only store
# (programs.claude-code.settings); the write fails with EROFS. The opencode half
# would succeed, and that is worse -- it would drop an unmanaged, unpinned file
# into a config tree home-manager otherwise owns, which the next generation
# would neither update nor remove.
#
# So the SAME renderer runs inside a build sandbox against a scratch HOME and
# this module takes its output. This is exactly the herdrIntegrations pattern in
# default.nix, and it is the reason a hook payload here can never document a
# protocol the installed binary does not speak: both come out of one derivation
# built from one pin.
#
# The claude half needs one extra step. Its payload has to reach
# programs.claude-code.settings.hooks as a Nix VALUE, and reading it back out of
# the derivation would mean readFile on a build output -- import-from-derivation
# in every home-manager eval. So the payload is hand-written below as
# `claudeHooks`, and the sandbox DIFFS the renderer's own output against it.
# Any drift -- a new lifecycle event, a changed flag, a different command shape
# -- fails the build with the diff on stderr. That is strictly stronger than the
# version-string grep herdrIntegrations uses: it compares the whole payload
# rather than trusting a constant to be bumped honestly.
{ lib, pkgs, config, ... }:

let
  cfg = config.cjlarose.llmAgents.aiMemory;

  # Only meaningful when there is a harness to hook. Both blocks below guard on
  # the relevant harness individually as well; this is the "is any of this worth
  # rendering" test.
  enabled = cfg.enable && cfg.package != null;

  # Upstream's vendored hook scripts, shipped in the package's own share/ --
  # see packages/ai-memory. install-hooks defaults to a compiled-in
  # /usr/local/share/ai-memory/hooks that does not exist on NixOS, so the
  # renderer below names this explicitly.
  #
  # Note these scripts are NOT what the installed hooks run. On a native
  # platform Claude Code gets a direct `ai-memory hook --event ...` command (see
  # hookCommand); the scripts are the portable fallback, and install-hooks
  # stages a copy into the data dir as a side effect. Pointing --hooks-dir at
  # the store is what stops it reaching for /usr/local during the render.
  hooksDir = "${cfg.package}/share/ai-memory/hooks";

  # The Claude Code lifecycle events ai-memory captures, mapped to the
  # kebab-case name each is passed to `hook --event` as -- upstream's own
  # CLAUDE_CODE_EVENTS table (render_shared.rs). Transcribed rather than
  # derived from a naming rule: this table is one side of the diff guard below,
  # and a rule that happened to reproduce a renamed event would defeat the
  # check it exists for. If upstream adds an event, the build fails here rather
  # than the fleet silently capturing less.
  claudeEvents = {
    SessionStart = "session-start";
    UserPromptSubmit = "user-prompt-submit";
    PreToolUse = "pre-tool-use";
    PostToolUse = "post-tool-use";
    PreCompact = "pre-compact";
    Stop = "stop";
    SessionEnd = "session-end";
    # Subagent boundaries, so the server can drop a whole nested session's
    # captures when a subagent ends rather than leaving them attributed to the
    # parent.
    SubagentStart = "subagent-start";
    SubagentStop = "subagent-stop";
    # The failure twins reuse their success handlers; the server reads the
    # error from the payload. Without StopFailure, a turn ended by an API error
    # has no end in the record.
    PostToolUseFailure = "post-tool-use";
    StopFailure = "stop";
  } // lib.optionalAttrs claudeInterrupt {
    # Fires instead of Stop when a turn is interrupted.
    Interrupt = "stop";
  };

  # Claude Code added the Interrupt hook event in 2.1.335, and an older release
  # shows a warning dialog about the unknown event at every launch.
  # install-hooks therefore asks `claude --version` and leaves the event out
  # for an older one, keeping it when the version is unknown. This mirrors that
  # rule from the version the host declares, and the render below runs the real
  # `claude` on PATH, so a declared version that disagrees with the package
  # fails the diff guard rather than installing the wrong event list.
  claudeInterrupt =
    cfg.claudeCodeVersion == null
    || lib.versionAtLeast cfg.claudeCodeVersion "2.1.335";

  # The hook command install-hooks renders for a native POSIX install: the
  # binary itself, not a shell script and not an env-var preamble. Claude Code
  # does not honour an `env` field on a hook entry, so everything the hook needs
  # arrives as argv.
  #
  # --data-dir is baked in, and that is the whole reason cfg.dataDir is an
  # explicit absolute path rather than something resolved from XDG at runtime:
  # the daemon resolves its data dir under systemd's environment and each hook
  # would resolve it again under an interactive shell's. Naming one path here
  # makes them agree by construction.
  #
  # No --auth-token, with or without auth: the native hook reads the key from
  # <dataDir>/auth-token by itself, so it never reaches the command line or a
  # generated settings file (see the auth options).
  #
  # The binary is named by its store path. Upstream renders a bare `ai-memory`
  # for a binary in the Nix store, because a path baked into a settings file it
  # owns goes stale once the store path is collected. Here home-manager
  # regenerates settings.json with every generation, so the path is always the
  # live one, and no hook depends on what PATH holds when it runs. The render
  # below maps upstream's bare name back before comparing.
  hookCommand = event:
    "${cfg.package}/bin/ai-memory"
    + " --data-dir ${cfg.dataDir}"
    + " hook --event ${event}"
    + " --agent claude-code"
    + " --server-url ${cfg.serverUrl}";

  # The value that goes into programs.claude-code.settings.hooks. An empty
  # matcher means "every event of this kind", which is right for capture hooks:
  # every prompt, every tool call, every session boundary.
  claudeHooks = lib.mapAttrs
    (name: event: [{
      matcher = "";
      hooks = [{
        type = "command";
        command = hookCommand event;
        timeout = claudeHookTimeout name;
      }];
    }])
    claudeEvents;

  # Seconds Claude Code waits on each hook: upstream's claude_hook_timeout_secs
  # (render_shared.rs). The events that fetch or write a briefing get longer.
  claudeHookTimeout = name:
    if builtins.elem name [ "SessionStart" "UserPromptSubmit" "PreCompact" ] then 30
    else if name == "SessionEnd" then 15
    else 10;

  # home.file target for the marker. Kept out of the config block because the
  # empty-relativeDir case ($HOME itself) must not produce "/.ai-memory.toml",
  # which home-manager would install at the filesystem root's name under $HOME.
  markerTarget =
    if cfg.marker.relativeDir == ""
    then ".ai-memory.toml"
    else "${cfg.marker.relativeDir}/.ai-memory.toml";

  # The MCP endpoint. install-mcp appends /mcp to a base URL; done here so the
  # hand-written entries below and the sandbox render agree by construction.
  mcpUrl = "${cfg.serverUrl}/mcp";

  # Claude Code's entry: `type = "http"`, the native remote-MCP shape. No
  # command, no args -- nothing is spawned.
  claudeMcpBase = { type = "http"; url = mcpUrl; };

  # opencode spells the same thing `remote`, and carries an explicit enabled
  # flag. Upstream emits all three keys; the diff guard holds us to that.
  opencodeMcpBase = { type = "remote"; url = mcpUrl; enabled = true; };

  # With auth on, both entries send this machine's API key, read from
  # <dataDir>/auth-token -- the same file the hooks read -- when the client
  # connects. The key never enters the store or a generated config file.
  #
  # Upstream's own answer for an authenticated Claude Code is a stdio
  # `ai-memory mcp-bridge` entry; a headersHelper keeps the plain HTTP entry
  # and spawns nothing per session. The diff guard below therefore compares
  # the base entries, which are exactly what upstream renders without a token.
  authTokenFile = "${cfg.dataDir}/auth-token";

  mcpHeadersHelper = pkgs.writeShellScript "ai-memory-mcp-headers" ''
    token=$(${pkgs.coreutils}/bin/cat ${lib.escapeShellArg authTokenFile}) || exit 1
    printf '{"Authorization":"Bearer %s"}' "$token"
  '';

  claudeMcp = claudeMcpBase
    // lib.optionalAttrs cfg.auth.enable { headersHelper = "${mcpHeadersHelper}"; };

  # opencode substitutes {file:...} when it loads its config. A missing file
  # makes opencode reject its whole config and refuse to start, so the key
  # must be in place before a generation with auth on is activated.
  opencodeMcp = opencodeMcpBase
    // lib.optionalAttrs cfg.auth.enable {
      headers.Authorization = "Bearer {file:${authTokenFile}}";
    };

  # What the renderer must agree with, in the shape each installer emits it.
  claudeExpected = pkgs.writeText "ai-memory-claude-hooks-expected.json"
    (builtins.toJSON { hooks = claudeHooks; });

  claudeMcpExpected = pkgs.writeText "ai-memory-claude-mcp-expected.json"
    (builtins.toJSON { mcpServers.ai-memory = claudeMcpBase; });

  opencodeMcpExpected = pkgs.writeText "ai-memory-opencode-mcp-expected.json"
    (builtins.toJSON { mcp.ai-memory = opencodeMcpBase; });

  # The Host header names the server accepts: upstream's default, plus any
  # name a reverse proxy forwards. Replacing the default rather than extending
  # it would lock out the local hooks, which dial 127.0.0.1.
  allowedHosts = [ "localhost" "127.0.0.1" "::1" ] ++ cfg.allowedHosts;

  rootTokenFile = "${cfg.dataDir}/auth-tokens/default";

  # Fails the unit with a readable message instead of letting the server start
  # tokenless or loop on a config error. The token and the pepper are created
  # by hand, once -- see the auth options.
  #
  # A blank token is "auth off" to ai-memory, so a whitespace-only file must
  # fail here too: with no users yet, the server would otherwise run tokenless
  # behind the reverse proxy.
  authPreflight = pkgs.writeShellScript "ai-memory-auth-preflight" ''
    if ! ${pkgs.gnugrep}/bin/grep -q '[^[:space:]]' ${lib.escapeShellArg rootTokenFile} 2>/dev/null; then
      echo "ai-memory: auth.enable is set but ${rootTokenFile} is missing or blank" >&2
      exit 1
    fi
    if [ -z "''${AI_MEMORY_AUTH__TOKEN_PEPPER:-}" ]; then
      echo "ai-memory: auth.enable is set but AI_MEMORY_AUTH__TOKEN_PEPPER is not in the environment (auth.environmentFile)" >&2
      exit 1
    fi
  '';

  # Run upstream's own renderer in a sandbox and take what it produces.
  #
  # `--config-file` points each agent at a scratch path, so nothing is merged
  # into (or read from) a real config: the claude output is ai-memory's hooks
  # ALONE, which is what makes the diff below a clean comparison rather than a
  # search through unrelated keys.
  #
  # Everything is rendered in the BUILD DIRECTORY and only the wanted files are
  # copied into $out. `--apply` writes a `.bak-<unix-timestamp>` next to any
  # file it mutates, and a timestamped filename in a derivation output is not
  # reproducible -- two builds of the same input would differ. Rendering aside
  # and copying deliberately is what keeps $out a function of its inputs.
  #
  # Lazy, like the herdr derivations in default.nix: only forced from a config
  # block that has already checked package != null.
  #
  # The render runs against a scratch data dir, because install-hooks stages
  # its fallback scripts into <data-dir>/hooks and the real one is not
  # writable here. Its path is mapped back to cfg.dataDir before the
  # comparison.
  #
  # The harnesses' own binaries are on PATH because upstream asks them what
  # they are: `claude --version` decides whether Interrupt is wired, and
  # `opencode --version` picks the plugin dialect, with no flag that selects
  # OpenCode 1.x instead.
  renderedHooks = pkgs.runCommand "ai-memory-hooks"
    {
      nativeBuildInputs = [ pkgs.jq ]
        ++ lib.optional config.programs.claude-code.enable
          config.programs.claude-code.package
        ++ lib.optional config.programs.opencode.enable
          config.programs.opencode.package;
      meta.description = "ai-memory lifecycle hook payloads, rendered from the pinned binary";
    }
    ''
      export HOME=$PWD/home
      scratchData=$PWD/data
      mkdir -p $HOME work $out

      # --- Claude Code -----------------------------------------------------
      # Rendered only to be CHECKED. The value home-manager actually installs is
      # the Nix-authored claudeHooks above, because reaching into a derivation
      # output for it would be import-from-derivation on every eval.
      echo '{}' > work/claude-settings.json
      ${cfg.package}/bin/ai-memory --data-dir "$scratchData" install-hooks \
        --agent claude-code \
        --apply \
        --hooks-dir ${hooksDir} \
        --server-url ${cfg.serverUrl} \
        --config-file work/claude-settings.json \
        >/dev/null

      # Map the render back to the paths this module installs: the real data
      # dir for the scratch one, and the store path for upstream's bare binary
      # name (see hookCommand). Both are anchored to the exact prefix, so any
      # other change to the command still reaches the diff.
      jq --arg bare "ai-memory --data-dir $scratchData " \
         --arg real "${cfg.package}/bin/ai-memory --data-dir ${cfg.dataDir} " \
        '.hooks[][].hooks[].command |= (if startswith($bare) then $real + ltrimstr($bare) else . end)' \
        work/claude-settings.json > work/claude-settings-mapped.json
      mv work/claude-settings-mapped.json work/claude-settings.json

      # Sorted keys on both sides: the renderer preserves insertion order
      # (serde_json is built with preserve_order) while builtins.toJSON sorts,
      # so an unsorted diff would fire on ordering alone.
      jq -S '{hooks}' work/claude-settings.json > actual.json
      jq -S '.'       ${claudeExpected}         > expected.json

      if ! diff -u expected.json actual.json > payload.diff; then
        echo "" >&2
        echo "ai-memory's Claude Code hook payload has changed." >&2
        echo "" >&2
        echo "The hand-written claudeHooks in llm-agents/ai-memory.nix no longer" >&2
        echo "matches what this ai-memory renders. It is hand-written to avoid" >&2
        echo "import-from-derivation; re-derive it from the diff below rather" >&2
        echo "than deleting this check." >&2
        echo "" >&2
        echo "  - expected (what this module installs)" >&2
        echo "  + actual   (what ai-memory ${cfg.package.version} renders)" >&2
        echo "" >&2
        cat payload.diff >&2
        exit 1
      fi

      # Keep the render, with the paths mapped as above. It is installed as
      # ~/.claude/hooks/ai-memory-rendered-payload.json, which is BOTH what
      # forces this derivation to be realised on a claude-only host (a plain
      # Nix value would put nothing in the closure) and the thing to read when
      # asking what ai-memory believes it registered. Rendering into work/ and
      # forgetting this copy left that a dangling symlink -- home-manager
      # symlinks without stat'ing, so it built clean and broke only on open.
      cp work/claude-settings.json "$out/claude-settings.json"

      # --- OpenCode ---------------------------------------------------------
      # Only when opencode is enabled: install-hooks and install-mcp both run
      # `opencode --version` to pick the plugin dialect, and fail without it.
      ${lib.optionalString config.programs.opencode.enable ''
      # No hand-written half and no diff: this one is a whole generated
      # TypeScript file, installed verbatim as a store symlink, so there is
      # nothing for it to drift from. It is a self-contained plugin -- its only
      # import is `type { Plugin }`, erased at load -- so no node_modules and no
      # runtime fetch.
      ${cfg.package}/bin/ai-memory --data-dir "$scratchData" install-hooks \
        --agent opencode \
        --apply \
        --server-url ${cfg.serverUrl} \
        --config-file $out/opencode-plugin.ts \
        >/dev/null

      # An empty or missing plugin would install silently and capture nothing,
      # which is the failure mode hardest to notice on a memory tool: sessions
      # look normal and the wiki just stays empty.
      test -s $out/opencode-plugin.ts || {
        echo "ai-memory rendered no opencode plugin" >&2
        exit 1
      }
      grep -q '${cfg.serverUrl}' $out/opencode-plugin.ts || {
        echo "the opencode plugin does not point at ${cfg.serverUrl}" >&2
        exit 1
      }
      ''}

      # --- MCP entries, both harnesses -------------------------------------
      # Same treatment as the claude hook payload: rendered here only to be
      # CHECKED against the hand-written Nix values, which are what
      # home-manager actually installs.
      checkMcp() {
        client="$1"; scratch="$2"; expected="$3"; filter="$4"

        echo '{}' > "$scratch"
        ${cfg.package}/bin/ai-memory --data-dir "$scratchData" install-mcp \
          --client "$client" \
          --apply \
          --server-url ${cfg.serverUrl} \
          --config-file "$scratch" \
          >/dev/null

        jq -S "$filter" "$scratch"  > "actual-$client.json"
        jq -S '.'       "$expected" > "expected-$client.json"

        if ! diff -u "expected-$client.json" "actual-$client.json" > "$client.diff"; then
          echo "" >&2
          echo "ai-memory's $client MCP entry has changed." >&2
          echo "" >&2
          echo "The hand-written value in llm-agents/ai-memory.nix no longer" >&2
          echo "matches what this ai-memory renders. Re-derive it from the" >&2
          echo "diff below rather than deleting this check." >&2
          echo "" >&2
          echo "  - expected (what this module installs)" >&2
          echo "  + actual   (what ai-memory ${cfg.package.version} renders)" >&2
          echo "" >&2
          cat "$client.diff" >&2
          exit 1
        fi
        cp "$scratch" "$out/$client-mcp.json"
      }

      checkMcp claude-code work/claude-mcp.json   ${claudeMcpExpected}   '{mcpServers}'
      ${lib.optionalString config.programs.opencode.enable ''
        checkMcp opencode    work/opencode-mcp.json ${opencodeMcpExpected} '{mcp}'
      ''}
    '';

  tomlFormat = pkgs.formats.toml { };

  wikiDir = "${cfg.dataDir}/wiki";

  # The `repoPath != null` half is not redundant with the assertion below: the
  # setup script interpolates the path, so a null would reach the derivation and
  # fail with a type error rather than the readable assertion message.
  wikiWorktreeWanted = cfg.wikiWorktree.enable && cfg.wikiWorktree.repoPath != null;

  # Same reasoning: the check script interpolates the url.
  wikiCloneWanted = cfg.wikiClone.enable && cfg.wikiClone.url != null;

  # Whichever git backing is in use: the unit that must put a repo at
  # <dataDir>/wiki before the daemon first opens it, and the branch the push
  # timer pushes. The assertions below allow at most one backing.
  wikiSetupUnit =
    if wikiCloneWanted then "ai-memory-wiki-clone.service"
    else if wikiWorktreeWanted then "ai-memory-wiki-worktree.service"
    else null;
  wikiBranch = if wikiCloneWanted then cfg.wikiClone.branch else cfg.wikiWorktree.branch;

  # Checks that <dataDir>/wiki is a clone of the configured remote with the
  # configured branch checked out, and refuses otherwise.
  #
  # It never clones. A first clone of a private repo needs credentials that a
  # unit starting at login does not reliably have, and it happens once per
  # machine, so it is left to a human. What this unit has to guarantee is the
  # ordering: the daemon must never start against a missing wiki, because
  # ai-memory would then git-init a standalone repo there and capture into it.
  wikiCloneCheck = pkgs.writeShellApplication {
    name = "ai-memory-wiki-clone-check";
    runtimeInputs = [ pkgs.git ];
    text = ''
      wiki=${lib.escapeShellArg wikiDir}
      url=${lib.escapeShellArg (toString cfg.wikiClone.url)}
      branch=${lib.escapeShellArg cfg.wikiClone.branch}

      if [ ! -e "$wiki" ]; then
        echo "$wiki does not exist. Clone the wiki there first:" >&2
        echo "  git clone --branch $branch $url $wiki" >&2
        exit 1
      fi

      # `.git` is a directory in a plain clone and a `gitdir:` pointer file in
      # a linked worktree, which is what an earlier wikiWorktree setup leaves.
      if [ ! -d "$wiki/.git" ]; then
        echo "$wiki is not a plain git clone (no .git directory)." >&2
        echo "If it is a linked worktree, remove it with \`git worktree remove\`" >&2
        echo "from its host repo once its work is pushed, then clone:" >&2
        echo "  git clone --branch $branch $url $wiki" >&2
        exit 1
      fi

      # Also catches the standalone repo ai-memory makes when it wins the
      # race: that one has no origin at all.
      actual=$(git -C "$wiki" remote get-url origin 2>/dev/null || true)
      if [ "$actual" != "$url" ]; then
        echo "$wiki has origin '$actual', not $url. Refusing to start." >&2
        exit 1
      fi

      # ai-memory commits to whatever HEAD is, so the wrong branch checked out
      # would quietly take every capture.
      head=$(git -C "$wiki" symbolic-ref --quiet --short HEAD || true)
      if [ "$head" != "$branch" ]; then
        echo "$wiki has '$head' checked out, not $branch. Refusing to start." >&2
        exit 1
      fi

      echo "wiki is a clone of $url on $branch"
    '';
  };

  # Attaches <dataDir>/wiki as a linked worktree of an orphan branch, once.
  #
  # Every branch below is either idempotent or a loud refusal. The one thing it
  # must never do is destroy an existing wiki: if ai-memory got there first and
  # made a standalone repo, that repo holds real captured history, and the
  # correct response is to stop and let a human move it rather than to "fix" the
  # layout by deleting it.
  wikiWorktreeSetup = pkgs.writeShellApplication {
    name = "ai-memory-wiki-worktree-setup";
    runtimeInputs = [ pkgs.git ];
    text = ''
      wiki=${lib.escapeShellArg wikiDir}
      repo=${lib.escapeShellArg (toString cfg.wikiWorktree.repoPath)}
      branch=${lib.escapeShellArg cfg.wikiWorktree.branch}

      if [ ! -d "$repo/.git" ] && [ ! -f "$repo/.git" ]; then
        echo "host repo $repo is not a git repository" >&2
        exit 1
      fi

      # Already attached. `.git` is a FILE in a linked worktree (a `gitdir:`
      # pointer) and a directory in a standalone repo, which is exactly the
      # discriminator needed here.
      if [ -f "$wiki/.git" ]; then
        actual=$(git -C "$wiki" rev-parse --path-format=absolute --git-common-dir)
        expected=$(git -C "$repo" rev-parse --path-format=absolute --git-common-dir)
        if [ "$actual" = "$expected" ]; then
          echo "wiki is already a linked worktree of $repo"
          exit 0
        fi
        echo "$wiki is a linked worktree of $actual, not of $repo." >&2
        echo "Refusing to re-point it; move or remove it by hand." >&2
        exit 1
      fi

      if [ -d "$wiki/.git" ]; then
        echo "$wiki is a STANDALONE git repository -- ai-memory initialised it" >&2
        echo "before this unit ran, and it holds captured history." >&2
        echo "" >&2
        echo "Nothing here will delete it. To adopt it into $repo:" >&2
        echo "  git -C $repo fetch $wiki refs/heads/master:refs/heads/$branch" >&2
        echo "  mv $wiki $wiki.premigration" >&2
        echo "  systemctl --user start ai-memory-wiki-worktree" >&2
        echo "(the orphan history is disjoint, so the fetch grafts it whole)" >&2
        exit 1
      fi

      # A leftover non-empty directory that is not a repo at all: also not ours
      # to delete.
      if [ -e "$wiki" ] && [ -n "$(ls -A "$wiki" 2>/dev/null)" ]; then
        echo "$wiki exists, is not a git repository, and is not empty" >&2
        exit 1
      fi

      mkdir -p "$(dirname "$wiki")"
      rmdir "$wiki" 2>/dev/null || true

      # Reattach if the branch is reachable AT ALL, create only if it is not.
      #
      # The test deliberately covers remote-tracking refs, not just local ones.
      # A fresh `git clone` -- which is exactly the disaster-recovery case this
      # whole worktree-plus-push arrangement exists for -- has the branch only
      # as refs/remotes/<remote>/<branch>. Checking refs/heads alone would miss
      # it there and fall through to creating an EMPTY orphan, whereupon
      # ai-memory captures into a branch sharing no history with the backed-up
      # one and every subsequent push is rejected non-fast-forward, silently,
      # for as long as nobody reads the timer's exit code.
      #
      # The remote half is matched with for-each-ref over refs/remotes/*/, not
      # with rev-parse: `git rev-parse <name>` walks refs/, refs/tags/,
      # refs/heads/ and refs/remotes/<name>, and never reaches
      # refs/remotes/<remote>/<name>. Only `worktree add` and `checkout` DWIM
      # that, which is the resolution being relied on one line below -- it sets
      # up tracking too, so nothing here has to name the remote or fetch first.
      # The glob also avoids hardcoding "origin", which is autoPush's option.
      if git -C "$repo" show-ref --verify --quiet "refs/heads/$branch" \
        || git -C "$repo" for-each-ref --format='%(refname)' "refs/remotes/*/$branch" \
           | grep -q .; then
        echo "attaching existing branch $branch as a worktree at $wiki"
        git -C "$repo" worktree add "$wiki" "$branch"
      else
        # `--orphan -b <branch> <path>` is the correct argument order; the
        # `--orphan <branch> <path>` form is rejected as "option '--orphan' and
        # commit-ish cannot be used together".
        echo "creating orphan branch $branch as a worktree at $wiki"
        git -C "$repo" worktree add --orphan -b "$branch" "$wiki"
      fi
    '';
  };

  # Nightly: sweep up anything ai-memory has not committed, then push.
  #
  # ai-memory commits at SessionEnd and on PreCompact checkpoints, so in the
  # normal case there is nothing to commit here. The sweep exists for the
  # abnormal one, which is precisely the case this timer is for: if the machine
  # dies mid-session, that session never reached SessionEnd, and push-only
  # backup would lose exactly the work the user most wanted kept.
  wikiPush = pkgs.writeShellApplication {
    name = "ai-memory-wiki-push";
    runtimeInputs = [ pkgs.git pkgs.openssh pkgs.gawk ];
    text = ''
      wiki=${lib.escapeShellArg wikiDir}
      remote=${lib.escapeShellArg cfg.autoPush.remote}
      branch=${lib.escapeShellArg wikiBranch}

      # No agent exists at 03:00 -- no ssh-agent socket, no unlocked desktop
      # keyring. IdentitiesOnly stops ssh offering other keys first and
      # tripping GitHub's auth-attempt limit; BatchMode turns any prompt into
      # an immediate failure instead of a unit that hangs until the next run.
      export GIT_SSH_COMMAND=${lib.escapeShellArg
        "ssh -i ${toString cfg.autoPush.sshKey} -o IdentitiesOnly=yes -o BatchMode=yes"}

      # The repo's `info/exclude` (in the COMMON git dir, so a worktree host's
      # applies too) and the global excludes file apply inside the wiki --
      # verified, and invisible:
      # an ignored page does not appear in `git status` at all, and ai-memory
      # commits with add_all, which treats "everything ignored" as "nothing to
      # commit". A page could therefore be dropped from history silently. Warn
      # rather than fail: a backup that refuses to run is worse than one that
      # is incomplete and says so.
      if ignored=$(git -C "$wiki" status --porcelain --ignored=matching | grep '^!!' || true); [ -n "$ignored" ]; then
        echo "WARNING: paths inside the wiki are git-ignored and will NOT be backed up." >&2
        echo "Check the repo's info/exclude and global core.excludesFile:" >&2
        echo "$ignored" >&2
      fi

      # ai-memory keeps its raw hook logs out of git: it untracks any file
      # named log.md or log-YYYY-MM.md whose first line after frontmatter is a
      # hook entry (`## [timestamp] ...`), and leaves it on disk. Both halves
      # of that test are needed, because an ordinary page may wear the name.
      # Staging them here would re-add every log each night, only for
      # ai-memory's next commit to drop them again. Returns 1 ("not a log")
      # whenever it is unsure, which keeps the file in the backup.
      is_hook_log() {
        awk '
          NR == 1 { sub(/^\xef\xbb\xbf/, "") }
          fm == 1 { if ($0 == "---") fm = 2; else if (NR > 64) exit; next }
          NR == 1 && $0 == "---" { fm = 1; next }
          /^[[:space:]]*$/ { next }
          { islog = ($0 ~ /^## \[/); decided = 1; exit }
          END { exit (decided && islog) ? 0 : 1 }
        ' "$1" 2>/dev/null
      }

      if [ -n "$(git -C "$wiki" status --porcelain)" ]; then
        git -C "$wiki" add -A
        git -C "$wiki" diff --cached --name-only -z --diff-filter=AM |
          while IFS= read -r -d "" path; do
            case "''${path##*/}" in
              log.md | log-[0-9][0-9][0-9][0-9]-[0-9][0-9].md) ;;
              *) continue ;;
            esac
            if is_hook_log "$wiki/$path"; then
              git -C "$wiki" rm --cached -q -- "$path"
            fi
          done
      fi

      if ! git -C "$wiki" diff --cached --quiet; then
        echo "committing wiki state ai-memory had not yet committed"
        # A distinct author from ai-memory's own `ai-memory <ai-memory@local>`:
        # this commit is the backup timer's, not the daemon's, and labelling it
        # otherwise would misattribute it in the history.
        git -C "$wiki" \
          -c user.name="ai-memory-backup" \
          -c user.email="ai-memory-backup@local" \
          commit -q -m "backup: wiki state uncommitted at backup time"
      fi

      # No --force, ever. The wiki branch only gains commits, so a push that
      # is rejected as non-fast-forward means something unexpected rewrote it,
      # and failing loudly is the correct outcome.
      git -C "$wiki" push "$remote" "refs/heads/$branch:refs/heads/$branch"
      echo "pushed $branch to $remote"
    '';
  };
in
{
  options.cjlarose.llmAgents.aiMemory = {
    enable = lib.mkEnableOption ''
      ai-memory: a local-first, git-backed session-memory server for coding
      agents, with lifecycle hooks for Claude Code and opencode, an MCP tool
      surface, and a read-only web browser over the wiki it builds.

      Runs as a loopback-only systemd user service. Capture, FTS5, the entity
      and graph indexes and rule-based handoffs need no LLM; `llm.provider`
      adds one, which is what turns a session ledger into a summary of what was
      learned. See that option for the difference, and for why the credential
      is read from a file rather than set here.

      Its wiki is a standalone local repo unless wikiClone or wikiWorktree
      gives it a remote -- see those options
    '';

    package = lib.mkOption {
      type = lib.types.nullOr lib.types.package;
      default = null;
      description = ''
        The ai-memory package: bin/ai-memory (CLI and daemon in one binary) plus
        upstream's vendored hook scripts at share/ai-memory/hooks. Required when
        enable is set.

        Both the daemon and the rendered hook payloads come from this one
        package, so the scripts can never speak a protocol the running server
        does not.
      '';
    };

    dataDir = lib.mkOption {
      type = lib.types.str;
      default = "${config.home.homeDirectory}/.local/share/ai-memory";
      description = ''
        Where ai-memory keeps everything: wiki/ (the git repo it commits into),
        db/memory.sqlite (derived and rebuildable from the wiki directory,
        including the hook logs that stay out of git), raw/, logs/,
        models/, config.toml and auth.json.

        This is upstream's own default location -- dirs::data_local_dir() plus
        "ai-memory" -- named explicitly rather than left implicit ON PURPOSE.
        The daemon resolves it under systemd's environment and every hook
        resolves it again under an interactive shell's; if that resolution is
        left to XDG_DATA_HOME the two can silently disagree and the hooks spool
        to a directory the server never reads. Naming one absolute path makes
        the divergence unrepresentable.

        Upstream's own default location, so the memory this accumulates is
        where every other ai-memory tool -- its CLI, its backup and restore
        subcommands -- expects to find it without being told.
      '';
    };

    serverUrl = lib.mkOption {
      type = lib.types.str;
      default = "http://127.0.0.1:49374";
      description = ''
        Base URL the hooks POST to and the MCP clients connect to. The socket
        the daemon opens is `bind`, a separate option that must address this
        same endpoint. Upstream's own default, restated here because it is
        baked into three generated artifacts, and all of them have to agree.

        Loopback only: the daemon is never bound beyond this host, and other
        machines reach it through a TLS reverse proxy (see allowedHosts and
        auth). Without auth the bind address is the only access control --
        anything that can reach the port can read every captured session and,
        with --enable-web, browse the whole wiki.
      '';
    };

    bind = lib.mkOption {
      type = lib.types.str;
      default = "127.0.0.1:49374";
      description = ''
        The address:port the daemon listens on. Upstream's default, restated
        because it is the only access control this configuration has -- see
        serverUrl, which must address the same socket.

        A separate option rather than something derived from serverUrl by
        string-munging the scheme off: the two are genuinely different values
        (one is a URL a client dials, one is a socket a server binds), and a
        regex between them would be a silent way to get a bind wrong.
      '';
    };

    runServer = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = ''
        Run the daemon on this host. False makes this host a client only: no
        ai-memory service, wiki units or push timer, and the hooks and MCP
        entries go to serverUrl on another host -- which must then be https
        with auth.enable set, so a key crosses the network only inside TLS.

        The client still needs <dataDir> for its hook spool and its API key
        (see auth.enable).
      '';
    };

    claudeCodeVersion = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      example = "2.1.289";
      description = ''
        The Claude Code version this host installs, which decides whether the
        Interrupt hook event is wired: Claude Code older than 2.1.335 does not
        know it and warns about it at every launch. Null wires it, as upstream
        does when it cannot learn the version.

        Declared rather than read from programs.claude-code.package because a
        wrapped package carries no version. The render runs the real `claude`,
        so a value that disagrees with the package fails the build.
      '';
    };

    enableWeb = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = ''
        Mount the read-only wiki browser at /web, plus the read-only /api/v1
        frontend API.

        On by default here because it is the only legible view of what the tool
        has actually captured: pages land at
        wiki/<workspace-uuid>/<project-uuid>/<page>.md, so UUID directories are
        what a plain `ls` shows.

        This flag is NOT the boundary of the unauthenticated surface, and
        turning it off does not make the daemon read-only. Without auth,
        /admin/* answers unauthenticated whether or not it is set, and the MCP
        tool surface handed to every agent includes memory_delete_page,
        memory_forget_sweep and memory_consolidate. Any local process can read,
        write and delete. Loopback is doing all the work -- see serverUrl and
        bind, which are asserted together for that reason. With auth, the web
        UI needs a login.

        Deletions are recoverable in the ordinary case: they land as commits on
        the wiki branch like anything else.
      '';
    };

    enableProfile = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = ''
        AI_MEMORY_PROFILE__ENABLED -- ai-memory's cross-project profile.

        Upstream turns it on by default for a single-operator server: a
        background job harvests preference-shaped sentences from past prompts
        into profile/ pages, and every SessionStart injects them as "your usual
        choices" for the agent to apply as defaults.

        Off by default here. Preferences already live in CLAUDE.md and skills,
        which are curated by hand; a second, automatic source that steers
        every session is not wanted. Its first run promoted single passing
        remarks ("switch to using opencode instead of claude code") into
        standing defaults.

        Turning it off stops the harvest and the injection but deletes
        nothing: remove existing entries with `ai-memory profile forget`.
      '';
    };

    allowedHosts = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      example = [ "ai-memory.example.ts.net" ];
      description = ''
        Host header names the server accepts beyond upstream's loopback
        defaults (localhost, 127.0.0.1, ::1), which are always kept. The
        server refuses any other Host with 403 as a DNS-rebinding defence, so a
        reverse proxy that forwards its public name needs that name here.
      '';
    };

    auth = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = false;
        description = ''
          Require a bearer token on every HTTP route, and send one from this
          host's hooks and MCP entries.

          Server side, the daemon reads its root token from
          <dataDir>/auth-tokens/default and the API-key pepper from
          auth.environmentFile. Both are created by hand, once, and never
          enter the store:

              umask 077; mkdir -p <dataDir>/auth-tokens
              head -c 32 /dev/urandom | base64 | tr -d '\n=/+' > <dataDir>/auth-tokens/default
              # and in auth.environmentFile:
              AI_MEMORY_AUTH__TOKEN_PEPPER=<another random value>

          The pepper must never change once a key exists: every key's hash
          depends on it. The first user must then be a root human
          (`ai-memory user add-human --role root`); with only non-root humans
          the server refuses to start. Each machine gets its own key,
          `ai-memory api-key add --username <user> --label <host>`.

          Client side, with or without a server here, the key lives in
          <dataDir>/auth-token (mode 600). The native hooks read it there and
          the MCP entries read it when they connect. The opencode plugin looks
          in $AI_MEMORY_DATA_DIR or upstream's default data dir instead, so it
          finds the key only while dataDir is left at its default.
          Create it before activating: opencode refuses to start when its
          config names a file that does not exist.

          Do not run `ai-memory auth enable` on a host this module manages: it
          rewrites Claude Code's MCP entry and gives the hooks the root token.

          Turning auth on makes the server multi-user: /admin and a few MCP
          tools (memory_forget_sweep, memory_restore_page) need the root token,
          and new sessions and handoffs record their owner. The CLI on the
          server host finds the root token in auth-tokens/ by itself.
        '';
      };

      environmentFile = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        example = "/home/you/.config/ai-memory/env";
        description = ''
          systemd EnvironmentFile holding `AI_MEMORY_AUTH__TOKEN_PEPPER`.
          ai-memory has no file form of the pepper, so it arrives through the
          environment. May be the same file as llm.environmentFile.
        '';
      };

      rootUsername = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = ''
          AI_MEMORY_AUTH__ROOT_USERNAME -- the name writes made with the root
          token are attributed to. Use the root human's username, so the root
          token and that user's API keys attribute alike.
        '';
      };

      trustedProxyCidrs = lib.mkOption {
        type = lib.types.listOf lib.types.str;
        default = [ ];
        example = [ "127.0.0.1/32" "::1/128" ];
        description = ''
          AI_MEMORY_AUTH__TRUSTED_PROXY_CIDRS -- peers whose X-Forwarded-For
          ai-memory believes, for the web login rate limit only. Behind a
          reverse proxy every request arrives from the proxy's address, so
          without this all clients share one login budget and any of them can
          exhaust it for the rest.
        '';
      };

      secureCookie = lib.mkOption {
        type = lib.types.bool;
        default = false;
        description = ''
          AI_MEMORY_AUTH__SECURE_COOKIE -- mark the web login cookie Secure.
          Required when the web UI is reached through an HTTPS reverse proxy;
          a browser on plain http would then never send it back.
        '';
      };
    };

    workspace = lib.mkOption {
      type = lib.types.str;
      default = "default";
      example = "personal";
      description = ''
        ai-memory's outermost scope -- a "life context", above projects. The
        server takes this as the fallback for hook events that arrive with no
        usable cwd; the marker file below is what sets it for real work.
      '';
    };

    marker = {
      enable = lib.mkEnableOption ''
        the `.ai-memory.toml` marker that decides how sessions are scoped into
        projects.

        ai-memory scopes memory BY CWD, one project per session, resolved by
        walking up from the cwd to $HOME and taking the NEAREST marker. There is
        no per-file-path routing: with an agent started at ~/workspaces/<task>/,
        an edit under web-api/ and one under internal-operations/ land in the
        same project no matter which repo each file is in. That is not a setting
        -- it is the whole scoping model, and `project_strategy = "repo-root"`
        does not change it (it derives a project from the checkout the cwd is
        INSIDE, and a task dir is ABOVE several checkouts)

      '';

      relativeDir = lib.mkOption {
        type = lib.types.str;
        default = "";
        example = "workspaces";
        description = ''
          Directory the marker is written into, RELATIVE TO $HOME. The empty
          string (the default) means $HOME itself, which is the widest possible
          placement: resolution stops at $HOME, so a marker there is the
          backstop every session falls through to, whether it starts under
          ~/workspaces, ~/repos, or anywhere else.

          Relative because this is a home.file target, which is always
          home-relative -- an absolute path would install at
          $HOME/<the absolute path>.

          Narrow it (e.g. "workspaces") only to scope the marker to one subtree
          and let sessions outside it resolve differently.
        '';
      };

      project = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        example = "cjlarose";
        description = ''
          Pin every session under this marker to ONE named project, instead of
          letting basename(cwd) make a project per directory.

          Null keeps upstream's default: project = basename(cwd), so each
          ~/workspaces/<task>/ becomes its own project. Setting a name collapses
          everything into a single bucket.

          The pin is what makes the MCP surface safe to enable here. The server
          keeps a "currently active project" pointer that MCP tools consult when
          a call omits workspace/project. Its default `per_actor` auto_scope
          mode keys that pointer by caller identity and session id, but this
          module's plain HTTP MCP entry forwards no session id, so every session
          of one identity (anonymous without auth, the one API user with it)
          shares ONE slot. Upstream documents the
          consequence plainly: it "collapses parallel sessions ... a hook firing
          from ~/repo-A overwrites the slot that a concurrent memory_query (with
          no explicit project) in ~/repo-B was about to read" (docs/auto-scope.md).
          Running several agents at once across different task dirs -- the normal
          case here -- would therefore let one agent's unscoped write land in
          another's project. With one project there is no other project to
          resolve to, so the whole class is gone by construction, and no
          `install-mcp --session-aware` stdio bridge is needed.

          What the pin does NOT cost: automatic session-resume. SessionEnd
          handoffs are selected by cwd PATH BOUNDARY, not by project
          (`auto_handoff_matches_cwd` -> `cwd_within`), so a session starting in
          ~/workspaces/task-B still receives task-B's baton and not the most
          recent one from anywhere. Only MANUAL handoffs (memory_handoff_begin,
          which sets from_session_id = None) are project-wide "whatever cwd they
          carry" and would cross tasks.

          What it does cost: the ability to scope a query to one task, and
          per-project consolidation/decay. Retrieval leans on FTS5, tags and the
          entity index instead of on scope.
        '';
      };

    };

    enableMcp = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = ''
        Register ai-memory's MCP server with each enabled harness, giving the
        agent the ~13 memory_* tools: memory_query, memory_recent,
        memory_write_page, memory_briefing, memory_handoff_*, memory_lint and
        the rest.

        This is the difference between a memory the agent can USE and one it
        merely feeds. Hooks alone capture everything and inject a handoff at
        session start, but the agent cannot ask a question mid-task or record
        something deliberately -- and `[recall] default_global` is read only by
        the MCP tools, so on a hooks-only install that marker key does nothing.

        A plain HTTP entry, not the `install-mcp --session-aware` stdio bridge.
        The bridge exists to forward a lifecycle session id so the server can
        key the active-project pointer per session; that is only needed when
        concurrent sessions can resolve to
        DIFFERENT projects. With marker.project pinned it is redundant -- see
        that option.
      '';
    };

    wikiClone = {
      enable = lib.mkEnableOption ''
        backing <dataDir>/wiki with a plain git clone of a repository that
        holds nothing but the wiki, instead of the standalone repo ai-memory
        would otherwise `git init` there.

        ai-memory commits straight to the checked-out branch, and autoPush
        pushes it. This is the simpler of the two backings; use wikiWorktree
        instead when the wiki has to share a repository with other history.

        The clone is made by hand, once per machine
        (`git clone --branch <branch> <url> <dataDir>/wiki`). A oneshot unit
        the daemon `Requires` and runs `After` checks it before the daemon
        first starts in a user-manager session, and again whenever a deploy
        changes the check -- right origin, right branch checked out -- and
        refuses otherwise, so the
        daemon never starts against a missing wiki and git-inits its own
      '';

      url = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        example = "git@github.com:you/ai-memory-wiki.git";
        description = ''
          The remote the wiki is cloned from, exactly as `origin` is set in the
          clone. Required when wikiClone.enable is set.
        '';
      };

      branch = lib.mkOption {
        type = lib.types.str;
        default = "main";
        description = ''
          The branch that must be checked out in the clone. ai-memory commits to
          HEAD, so this is where captures land, and what autoPush pushes.
        '';
      };
    };

    wikiWorktree = {
      enable = lib.mkEnableOption ''
        backing <dataDir>/wiki with a linked git worktree of an ORPHAN branch in
        an existing repository, instead of the standalone repo ai-memory would
        otherwise `git init` there.

        Only `wiki/` is redirected. `db/` (derived and rebuildable from the
        markdown), `raw/`, `logs/` and `models/` stay local, so what lands in the
        repo is exactly the durable content. The raw hook logs in wiki/
        (`log-YYYY-MM.md`) stay out of git too -- ai-memory untracks them -- so
        the captured observations they hold survive only on this machine.

        This works because ai-memory's git surface is minimal and append-only:
        it opens the repo, commits to HEAD, and reads history. There is no
        set_head, reset, checkout, or remote anywhere in its wiki crate -- so it
        appends to whichever branch the worktree has checked out and cannot
        disturb the main checkout. Its `open_or_init` only initialises when
        `Repository::open` FAILS, and libgit2 opens a linked worktree (a `.git`
        pointer file) fine, so an existing worktree is adopted rather than
        clobbered.

        An ORPHAN branch specifically: its history is disjoint from the host
        repo's, so ai-memory's per-session commits never interleave with the
        repo's real history and cannot be merged into it by accident. The two
        share only an object store.

        Ordering is load-bearing. The worktree must exist BEFORE ai-memory
        first opens the data dir, or ai-memory wins the race and git-inits a
        standalone repo that then has to be migrated by hand. That is why this
        is a oneshot unit the daemon `Requires` and runs `After`, rather than an
        activation script
      '';

      repoPath = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        example = "/home/you/repos/you/llm-wiki";
        description = ''
          Absolute path to the MAIN worktree of the repository to host the
          orphan branch. Required when wikiWorktree.enable is set.

          Note what this does to that repo: it gains a branch ref and a
          `.git/worktrees/<name>/` administrative directory, and its object
          store accumulates ai-memory's per-session commits permanently. Point
          it at a repo where that is wanted, not merely tolerable.
        '';
      };

      branch = lib.mkOption {
        type = lib.types.str;
        default = "ai-memory";
        description = ''
          Name of the orphan branch holding the wiki. Created on first run if
          absent; an existing branch is checked out as-is, so this is also how
          a wiki restored from the remote is re-attached on a new machine.
        '';
      };
    };

    autoPush = {
      enable = lib.mkEnableOption ''
        a nightly systemd user timer that commits any straggling wiki state and
        pushes the branch to its remote, so the memory survives losing this
        machine.

        ai-memory NEVER pushes on its own -- `git2::Remote` is not constructed
        anywhere in the tree, which is a deliberate upstream choice, not an
        oversight. So this is the piece that makes the wiki durable off-host,
        and it is plain git rather than anything ai-memory provides.

        Requires wikiClone or wikiWorktree, since a standalone `git init`ed
        wiki has no remote to push to.

        Read the sshKey description before enabling: this publishes captured
        session content to whatever the remote is
      '';

      remote = lib.mkOption {
        type = lib.types.str;
        default = "origin";
        description = "Git remote to push the wiki branch to.";
      };

      onCalendar = lib.mkOption {
        type = lib.types.str;
        default = "daily";
        example = "*-*-* 03:30:00";
        description = ''
          systemd OnCalendar expression. `daily` is midnight. The timer is
          Persistent, so a run missed while the machine was off fires shortly
          after the next boot rather than being skipped.
        '';
      };

      sshKey = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        example = "/home/you/.ssh/id_ed25519";
        description = ''
          Absolute path to a PASSPHRASELESS ssh private key with push access to
          the remote. Required when autoPush.enable is set.

          Named explicitly, and used with IdentitiesOnly plus BatchMode, because
          a timer has no agent: there is no ssh-agent socket and no desktop
          session to unlock a 1Password agent at 03:00. A passphrase-protected
          key, or reliance on an agent, means the push simply fails every night
          -- silently, since nothing watches a timer's exit code.

          WHAT THIS SENDS. The wiki holds captured session content: prompts,
          tool calls, file paths, and rule-based summaries of the work. Pushing
          copies all of it to the remote, permanently and beyond your control
          once it lands. ai-memory sanitises credentials on the way in with a
          typestate that makes skipping the scrubber a compile error, covering
          bearer tokens, vendor key prefixes, JWTs, PEM blocks, URL credentials,
          generic `*_KEY=` shapes and .ssh/.aws/.gnupg paths -- but it has a
          DOCUMENTED GAP: a bare high-entropy string with no prefix and no
          `NAME=` shape is not recognised and passes through. Push to a private
          remote, and treat the branch as carrying secrets even though it mostly
          does not.
        '';
      };
    };

    llm = {
      provider = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        example = "anthropic";
        description = ''
          AI_MEMORY_LLM_PROVIDER. Null leaves the daemon in zero-LLM mode.

          Zero-LLM is not a crippled mode -- FTS5, the entity and graph
          indexes, capture, and rule-based handoffs all work without a provider
          -- but it is a MATERIALLY different product. The rule-based session
          summary records that a session happened and roughly how many tools it
          used: its "Tool calls" section is a count per coarse class
          (`tool file: 1`, `tool non-file: 1`, `tool unknown: 2`) with no tool
          names, no paths and no results, and its handoff restates the opening
          prompt under three headings. A provider is what turns that ledger
          into a summary of what was actually learned.

          Never set this to `anthropic-oauth`. That mode borrows a Claude
          subscription's OAuth credentials for API calls, which ai-memory's own
          documentation calls against Anthropic's usage policies. An API key is
          the supported path; the assertion below refuses the other.
        '';
      };

      model = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        example = "claude-haiku-4-5-20251001";
        description = ''
          AI_MEMORY_LLM_MODEL. Null takes the provider's built-in default --
          name one explicitly rather than inheriting a default that can move
          under a version bump and change the bill without a config change.

          Consolidation is bounded but not small: upstream's defaults cap it at
          100,000 input and 32,000 output tokens per call. Those are ceilings, so
          a typical session costs a fraction of them -- but size the choice
          against the ceiling, not the median. On Haiku 4.5 ($1/MTok in,
          $5/MTok out) a worst-case call is about $0.26 and a typical one a cent
          or two; the same call on an Opus-tier model would be roughly 5x that.

          Prefer a dated snapshot over a floating alias here. This is a nix
          config whose whole point is that a rebuild is reproducible; an alias
          that silently rolls onto a new model would change both behaviour and
          cost with no diff to show for it.
        '';
      };

      consolidateOnSessionEnd = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = ''
          AI_MEMORY_CONSOLIDATE_ON_SESSION_END -- run LLM consolidation when a
          session ends, not only on PreCompact and explicit memory_consolidate.

          On by default here because OFF is the surprising case: with a provider
          configured but this unset, upstream still writes the rule-based
          session page at SessionEnd and the LLM never touches it. The provider
          would then only fire for sessions long enough to compact, or when an
          agent explicitly asks -- so most sessions keep the ledger-shaped
          summary that having a provider was supposed to fix, and nothing says
          why.

          This is the setting that costs money per session. Turning it off keeps
          the provider available for PreCompact and on-demand consolidation
          while dropping the per-session charge.

          The work is durably queued AFTER the deterministic session page and
          handoff are written, then run by a bounded retrying worker outside the
          hook response -- so a provider outage delays the richer summary rather
          than losing the session.
        '';
      };

      environmentFile = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        example = "/home/you/.config/ai-memory/env";
        description = ''
          Absolute path to a systemd EnvironmentFile holding the provider's API
          key, e.g. a single line `ANTHROPIC_API_KEY=sk-ant-...`. Required
          whenever `provider` is set.

          A path rather than a value, and read at RUNTIME rather than baked in,
          because everything Nix evaluates lands in the world-readable store: a
          key passed as an option value would be readable by every user on the
          machine and preserved in every generation that referenced it. This
          file is yours to create, `chmod 600`, and keep out of git -- the same
          shape as the other secrets on this fleet, which live beside their
          service rather than inside a Nix expression.

          systemd EnvironmentFile is not shell: one KEY=value per line, no
          `export`, and no quoting unless the value itself contains quotes.

          Referenced WITHOUT systemd's leading `-`, so a missing or unreadable
          file fails the unit loudly at start. The tolerant form would leave the
          daemon running with a provider configured and no credential, which
          degrades to silence -- summaries quietly stop improving and nothing
          says why. A dead daemon is noticed within one session.
        '';
      };
    };

    requireScopedMcp = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = ''
        Refuse to build when MCP is enabled on a per-task project layout
        (marker.project = null), which is the combination that exposes the
        active-project collision documented in upstream's docs/auto-scope.md.

        On by default because that combination is safe in a single session and
        silently wrong with concurrent agents -- the failure is a page filed
        under the wrong task, which looks like nothing at all until you go
        looking for it. Set false to take the risk knowingly (e.g. after
        installing the session-aware stdio bridge, which this module does not
        wire).
      '';
    };

  };

  config = lib.mkMerge [
    (lib.mkIf enabled {
      # The CLI on PATH: `ai-memory curator`, `ai-memory show`, and the status
      # and backup subcommands are all things a human runs at the keyboard,
      # not just things the hooks call.
      home.packages = [ cfg.package ];

      # The daemon. One process owns the data dir -- the Wiki holds a
      # mutation_lock and bootstrap is mutex-serialised -- so Claude Code and
      # opencode can both write through it concurrently and safely. A user
      # service rather than a system one because the wiki it commits into is
      # this user's, and so is every session it captures.
      #
      # Reading its log needs sudo despite being a user unit:
      #
      #     sudo journalctl _SYSTEMD_USER_UNIT=ai-memory.service -n 50
      #
      # The obvious `journalctl --user -u ai-memory` fails with "No journal
      # files were opened due to insufficient permissions" unless the user is
      # in the systemd-journal group, which cjlarose is not (users + wheel
      # only). The daemon also keeps its own log under <dataDir>/logs/, which
      # needs no privileges at all and is usually the easier read.
      systemd.user.services.ai-memory = lib.mkIf cfg.runServer {
        Unit = {
          Description = "ai-memory session-memory server (loopback, zero-LLM)";
          Documentation = "https://github.com/akitaonrails/ai-memory";
          # Ordering, not decoration. ai-memory git-inits a STANDALONE repo at
          # <dataDir>/wiki the first time it opens a data dir with no repo
          # there. If the daemon wins that race the git backing can no longer
          # be set up without a hand migration -- so when one is wanted, its
          # unit is a hard requirement: Requires => it must succeed, After =>
          # it must finish first.
          Requires = lib.optional (wikiSetupUnit != null) wikiSetupUnit;
          After = lib.optional (wikiSetupUnit != null) wikiSetupUnit;
        };
        Service = {
          Type = "simple";
          # --bind restated rather than left to the config default: it should
          # not be possible for a changed default to widen it silently. Without
          # auth, loopback is the only access control.
          ExecStart = lib.concatStringsSep " " ([
            "${cfg.package}/bin/ai-memory"
            "--data-dir ${cfg.dataDir}"
            "serve"
            "--transport http"
            "--bind ${cfg.bind}"
            "--workspace ${cfg.workspace}"
          ]
          # Name the pinned project here too. `serve` takes a --project for
          # events that arrive with no usable cwd, and defaults it to "scratch"
          # -- so leaving it unset creates a second, permanently empty project
          # that shows up in /api/v1/projects and the web UI beside the real
          # one. Cosmetic, but it contradicts the single-project story at a
          # glance, which is the story the whole scoping design rests on.
          ++ lib.optional (cfg.marker.project != null) "--project ${cfg.marker.project}"
          ++ lib.optional cfg.enableWeb "--enable-web");
          # Provider selection lives in the unit; the CREDENTIAL does not. The
          # key arrives from environmentFile at start, so it is never a store
          # path and never in a generation.
          Environment =
            lib.optional (cfg.llm.provider != null)
              "AI_MEMORY_LLM_PROVIDER=${cfg.llm.provider}"
            ++ lib.optional (cfg.llm.model != null)
              "AI_MEMORY_LLM_MODEL=${cfg.llm.model}"
            # Only meaningful with a provider; setting it alone would be a flag
            # the daemon reads and can never act on.
            ++ lib.optional (cfg.llm.provider != null && cfg.llm.consolidateOnSessionEnd)
              "AI_MEMORY_CONSOLIDATE_ON_SESSION_END=true"
            # Explicit either way: upstream's default is `auto`, which means on
            # for a single operator.
            ++ [ "AI_MEMORY_PROFILE__ENABLED=${lib.boolToString cfg.enableProfile}" ]
            ++ lib.optional (cfg.allowedHosts != [ ])
              "AI_MEMORY_ALLOWED_HOSTS=${lib.concatStringsSep "," allowedHosts}"
            ++ lib.optionals cfg.auth.enable ([
              "AI_MEMORY_AUTH__BEARER_TOKEN_FILE=${rootTokenFile}"
            ]
            ++ lib.optional (cfg.auth.rootUsername != null)
              "AI_MEMORY_AUTH__ROOT_USERNAME=${cfg.auth.rootUsername}"
            ++ lib.optional cfg.auth.secureCookie
              "AI_MEMORY_AUTH__SECURE_COOKIE=true"
            ++ lib.optional (cfg.auth.trustedProxyCidrs != [ ])
              "AI_MEMORY_AUTH__TRUSTED_PROXY_CIDRS=${lib.concatStringsSep "," cfg.auth.trustedProxyCidrs}");
          # No leading `-`: fail loudly rather than run credential-less. See
          # the environmentFile option.
          EnvironmentFile = lib.unique (
            lib.optional (cfg.llm.environmentFile != null) cfg.llm.environmentFile
            ++ lib.optional (cfg.auth.enable && cfg.auth.environmentFile != null)
              cfg.auth.environmentFile);
          ExecStartPre = lib.optional cfg.auth.enable "${authPreflight}";
          Restart = "on-failure";
          RestartSec = "5s";
          # Upstream's own unit sets both. Cheap, and this process reads a git
          # repo full of the user's work.
          NoNewPrivileges = true;
          PrivateTmp = true;
        };
        Install.WantedBy = [ "default.target" ];
      };
    })

    # --- wiki as a plain clone -----------------------------------------------
    (lib.mkIf (enabled && cfg.runServer && wikiCloneWanted) {
      systemd.user.services.ai-memory-wiki-clone = {
        Unit = {
          Description = "Check ai-memory's wiki is the expected git clone";
          # RemainAfterExit + this ordering means it runs once per boot before
          # the daemon.
          Before = [ "ai-memory.service" ];
          # The daemon and the push Require this unit, so stopping it stops
          # them too. sd-switch stop-starts a changed active unit by default,
          # and starting this one again does not bring the daemon back: a
          # deploy that changed only this unit would leave ai-memory down, as
          # reproduced with throwaway units for CJL-109. A restart is passed on
          # to the units that Require it, so the daemon comes back, and a new
          # check that fails stops it and fails the switch loudly.
          X-SwitchMethod = "restart";
        };
        Service = {
          Type = "oneshot";
          RemainAfterExit = true;
          ExecStart = "${wikiCloneCheck}/bin/ai-memory-wiki-clone-check";
        };
        Install.WantedBy = [ "default.target" ];
      };
    })

    # --- wiki as a linked worktree of an orphan branch -----------------------
    (lib.mkIf (enabled && cfg.runServer && wikiWorktreeWanted) {
      systemd.user.services.ai-memory-wiki-worktree = {
        Unit = {
          Description = "Attach ai-memory's wiki to an orphan branch worktree";
          # RemainAfterExit + this ordering means it runs once per boot before
          # the daemon, and is a no-op on every run after the first.
          Before = [ "ai-memory.service" ];
          # Same reason as ai-memory-wiki-clone: the daemon and the push
          # Require this unit, and a stop-start of it would leave them down.
          X-SwitchMethod = "restart";
        };
        Service = {
          Type = "oneshot";
          RemainAfterExit = true;
          ExecStart = "${wikiWorktreeSetup}/bin/ai-memory-wiki-worktree-setup";
        };
        Install.WantedBy = [ "default.target" ];
      };
    })

    # --- nightly push --------------------------------------------------------
    (lib.mkIf (enabled && cfg.runServer && wikiSetupUnit != null
      && cfg.autoPush.enable && cfg.autoPush.sshKey != null) {
      systemd.user.services.ai-memory-push = {
        Unit = {
          Description = "Push ai-memory's wiki branch to its remote";
          # Nothing to push before the wiki repo is in place.
          Requires = [ wikiSetupUnit ];
          After = [ wikiSetupUnit "network-online.target" ];
        };
        Service = {
          Type = "oneshot";
          ExecStart = "${wikiPush}/bin/ai-memory-wiki-push";
        };
      };

      systemd.user.timers.ai-memory-push = {
        Unit.Description = "Nightly ai-memory wiki push";
        Timer = {
          OnCalendar = cfg.autoPush.onCalendar;
          # A run missed while the machine was off fires after the next boot
          # rather than being skipped -- which is the whole point on a machine
          # that is not up 24/7.
          Persistent = true;
          RandomizedDelaySec = "15m";
        };
        Install.WantedBy = [ "timers.target" ];
      };
    })

    # --- the marker that decides project scoping -----------------------------
    # Written through home.file so it is a store symlink like everything else,
    # and so the scoping the module declares is the scoping in force.
    (lib.mkIf (enabled && cfg.marker.enable) {
      home.file.${markerTarget}.source =
        tomlFormat.generate "ai-memory-marker.toml" ({
          workspace = cfg.workspace;
        } // lib.optionalAttrs (cfg.marker.project != null) {
          project = cfg.marker.project;
        });
    })

    # --- MCP: the agent-facing surface ---------------------------------------
    # Both harnesses get a plain HTTP entry pointed at the same loopback server
    # the hooks POST to. Nothing is stdio-bridged and nothing is spawned per
    # session -- see enableMcp and marker.project for why the session-aware
    # bridge is unnecessary once the project is pinned.
    #
    # Hand-written on both sides and diffed against upstream's own renderer in
    # the sandbox, exactly like the claude hook payload: these are Nix values
    # that have to reach home-manager options, and reading them out of a
    # derivation would be import-from-derivation on every eval.
    (lib.mkIf (enabled && cfg.enableMcp && config.programs.claude-code.enable) {
      # Merges with the playwright entry home/cjlarose defines under its
      # enablePlaywrightMcp flag; home-manager surfaces the union as a
      # generated .mcp.json wired on via --plugin-dir.
      programs.claude-code.mcpServers.ai-memory = claudeMcp;
    })

    (lib.mkIf (enabled && cfg.enableMcp && config.programs.opencode.enable) {
      # opencode's own native config key, same shape as the superpowers
      # skills.paths entry already set in default.nix -- not a plugin.
      # `type = "remote"` is opencode's spelling for an HTTP MCP server, and it
      # works against ai-memory's stateless transport with no mcp-remote shim.
      programs.opencode.settings.mcp.ai-memory = opencodeMcp;
    })

    # --- Claude Code ---------------------------------------------------------
    # Merges into the programs.claude-code.settings the consumer defines (see
    # home/cjlarose), exactly as the herdr SessionStart registration does. Note both this and
    # herdr define settings.hooks.SessionStart; home-manager merges the two
    # lists, and Claude Code runs every registered SessionStart hook, so they
    # coexist rather than one winning.
    (lib.mkIf (enabled && config.programs.claude-code.enable) {
      programs.claude-code.settings.hooks = claudeHooks;

      # This is what makes the diff guard actually RUN on a claude-only host.
      #
      # The payload above is a plain Nix value and mentions renderedHooks
      # nowhere, so nothing else here would put that derivation in the
      # generation's closure -- and a derivation that is never realised never
      # checks anything. (`builtins.seq` does not help: it forces the
      # derivation to weak head normal form, i.e. evaluates it, which is not
      # the same as building it.) Referencing an output file as a home.file
      # source is what pulls it into the closure and forces the build.
      #
      # It is worth installing on its own account too: it is the renderer's
      # output (with the scratch data dir and bare binary name mapped back), so
      # it is the thing to read when asking what ai-memory believes it
      # registered, without re-running anything.
      home.file.".claude/hooks/ai-memory-rendered-payload.json".source =
        "${renderedHooks}/claude-settings.json";
    })

    # --- opencode ------------------------------------------------------------
    # A generated plugin file, installed verbatim. opencode scans
    # ~/.config/opencode/plugins/ at startup and home-manager's programs.opencode
    # does not manage that directory, so there is nothing to collide with -- and
    # nothing to register either.
    #
    # opencode must be RESTARTED to pick up a changed plugin; a home-manager
    # switch alone will not do it.
    (lib.mkIf (enabled && config.programs.opencode.enable) {
      xdg.configFile."opencode/plugins/ai-memory.ts".source =
        "${renderedHooks}/opencode-plugin.ts";
    })

    {
      assertions = [
        {
          assertion = !cfg.enable || cfg.package != null;
          message = "cjlarose.llmAgents.aiMemory.enable is true but cjlarose.llmAgents.aiMemory.package is unset.";
        }
        {
          assertion = cfg.llm.provider != "anthropic-oauth";
          message = ''
            cjlarose.llmAgents.aiMemory.llm.provider is set to
            "anthropic-oauth", which borrows a Claude subscription's OAuth
            credentials for API calls. ai-memory's own documentation calls that
            against Anthropic's usage policies. Use "anthropic" with an API key.
          '';
        }
        {
          assertion = !cfg.wikiWorktree.enable || cfg.wikiWorktree.repoPath != null;
          message = "cjlarose.llmAgents.aiMemory.wikiWorktree.enable is true but wikiWorktree.repoPath is unset.";
        }
        {
          assertion = !cfg.wikiClone.enable || cfg.wikiClone.url != null;
          message = "cjlarose.llmAgents.aiMemory.wikiClone.enable is true but wikiClone.url is unset.";
        }
        {
          # Both would claim <dataDir>/wiki, with contradictory ideas of what
          # belongs there.
          assertion = !(cfg.wikiClone.enable && cfg.wikiWorktree.enable);
          message = "cjlarose.llmAgents.aiMemory: wikiClone and wikiWorktree are both enabled; pick one.";
        }
        {
          assertion = !cfg.autoPush.enable || cfg.autoPush.sshKey != null;
          message = ''
            cjlarose.llmAgents.aiMemory.autoPush.enable is true but
            autoPush.sshKey is unset. A systemd timer has no ssh-agent and no
            unlocked keyring, so the key must be named explicitly and must be
            passphraseless -- otherwise every nightly push fails silently.
          '';
        }
        {
          # Push-without-remote is not a degraded mode, it is a no-op: a
          # standalone `git init`ed wiki has no remote, so the unit would fail
          # every night against a repo that can never accept it.
          assertion = !cfg.autoPush.enable || cfg.wikiClone.enable || cfg.wikiWorktree.enable;
          message = ''
            cjlarose.llmAgents.aiMemory.autoPush.enable is true but neither
            wikiClone nor wikiWorktree is enabled. Without one, ai-memory's
            wiki is a standalone repository with no remote and there is nothing
            to push to.
          '';
        }
        {
          # Enabling MCP on a per-task layout is the one combination that walks
          # into the active-project collision upstream documents. It is not
          # wrong in a single-agent session, so this is a WARNING's job, not an
          # assertion's -- but the module has no warnings channel, and silently
          # shipping it would defeat the reasoning in marker.project.
          assertion = !(cfg.enableMcp && cfg.marker.enable && cfg.marker.project == null
            && config.cjlarose.llmAgents.aiMemory.requireScopedMcp);
          message = ''
            cjlarose.llmAgents.aiMemory enables MCP with per-task projects
            (marker.project = null). For an anonymous MCP caller with no session
            id the server's active-project pointer is one process-wide slot, so
            with concurrent agents in different task dirs an unscoped memory_query or
            memory_write_page can resolve to another session's project --
            upstream documents this in docs/auto-scope.md.

            Pick one: set marker.project to pin a single project (simplest), or
            set requireScopedMcp = false to accept the risk deliberately, or
            turn enableMcp off.
          '';
        }
        {
          # BOTH halves, because they are separate options by design: serverUrl
          # is what clients dial, bind is the socket the daemon opens. Asserting
          # only on serverUrl left the actual exposure unchecked -- bind =
          # "0.0.0.0:49374" passed every assertion here and published a
          # tokenless server to the network, which is precisely what this exists
          # to prevent.
          #
          # The bind test is on the host part only: a bare port, or an address
          # that is not loopback, both fail. A client-only host binds nothing;
          # the next assertion covers it.
          assertion = !cfg.enable || !cfg.runServer
            || ((lib.hasPrefix "http://127.0.0.1:" cfg.serverUrl
                 || lib.hasPrefix "http://localhost:" cfg.serverUrl
                 || lib.hasPrefix "http://[::1]:" cfg.serverUrl)
                && (lib.hasPrefix "127.0.0.1:" cfg.bind
                    || lib.hasPrefix "localhost:" cfg.bind
                    || lib.hasPrefix "[::1]:" cfg.bind));
          message = ''
            cjlarose.llmAgents.aiMemory.serverUrl and .bind must BOTH be
            loopback on a host that runs the daemon. Without auth the bind
            address is the only thing keeping captured sessions and the whole
            wiki off the network -- and the unauthenticated surface is wider
            than the web UI: /admin/* answers without a token regardless of
            enableWeb, and the MCP tools include memory_delete_page and
            memory_forget_sweep.

            To share the server, keep it on loopback, set auth.enable, and
            front it with a TLS reverse proxy named in allowedHosts.
          '';
        }
        {
          # A client sends its API key on every hook and MCP call; over plain
          # http to another host that key, and every captured prompt, would
          # cross the network in the clear.
          assertion = !cfg.enable || cfg.runServer
            || (cfg.auth.enable && lib.hasPrefix "https://" cfg.serverUrl);
          message = ''
            cjlarose.llmAgents.aiMemory.runServer is false, so serverUrl names
            another host's server. It must be https:// and auth.enable must be
            set.
          '';
        }
        {
          # The preflight would catch it too, but only at start, and then the
          # unit restarts every five seconds.
          assertion = !cfg.enable || !cfg.runServer || !cfg.auth.enable
            || cfg.auth.environmentFile != null;
          message = ''
            cjlarose.llmAgents.aiMemory.auth.enable is set on a host that runs
            the daemon, but auth.environmentFile is unset. The API-key pepper
            (AI_MEMORY_AUTH__TOKEN_PEPPER) can only arrive through it.
          '';
        }
        {
          assertion = !cfg.enable || cfg.runServer
            || !(cfg.wikiClone.enable || cfg.wikiWorktree.enable || cfg.autoPush.enable);
          message = ''
            cjlarose.llmAgents.aiMemory.runServer is false, but wikiClone,
            wikiWorktree or autoPush is enabled. Those belong to the host that
            runs the daemon.
          '';
        }
      ];
    }
  ];
}
