# cjlarose's agent conventions, shared by every host where agents do his work
# (ns1010301 and xps15): the ~/repos + ~/workspaces layout, the rule that a
# workspace is named for its Linear issue, and the commit and PR conventions.
#
# The layout: ~/repos/<owner>/<repo> holds a read-only checkout of each repo's
# default branch, named for the canonical owner, and all writing happens in
# per-task ~/workspaces/<task>/ directories holding one linked worktree per
# repo. Both roots are two levels deep. Kept out of ./default.nix, which fans
# out to every linux host, so hosts without agents keep the old layout.
{ ... }:
{
  cjlarose.neovim.projectWorkspaces = [ "~/repos" "~/workspaces" ];
  cjlarose.neovim.projectMaxDepth = 2;
  cjlarose.llmAgents.claude.workspaceLayout.enable = true;
  # cjlarose's work is tracked in Linear, so workspaces are keyed to a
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
  # Commit-message conventions, and the GitHub ones separately -- these
  # hosts do both, but they are independent modules because a commit
  # message is git's artifact and a PR description is GitHub's.
  #
  # No commitExtraInstructions: cjlarose wants the model disclosure the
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
}
