---
name: iterm-session
description: "Launch a separate top-level interactive Claude Code process through the iTerm2 Python API: an orchestration level ABOVE agents and teammates, with its own conversation and lifecycle, in a named git worktree with an explicit model and task brief. Recommended when substantial work belongs in another repository: launch from that repo's root so the harness initializes its project memory and other launch-directory-scoped features there. TRIGGER: the user asks to spawn/open/start another session, delegate work into a new terminal tab or window, or says «спавни сессию», «отдай в новую сессию», «запусти в iterm». Choose the window by work track: usually one window is one track, but a mixed window is not a track. Not for an in-process subagent, a background review skill, or sending work to an already-running session."
compatibility: macOS, iTerm2 Python API enabled, uv, git, claude CLI, POSIX-compatible shell
---

# Launch an interactive session

Create a new tab, never type into an existing working terminal. Use the bundled launcher rather than writing another one-off iTerm script. It does not change permissions, move existing tabs, or create a worktree itself: `claude --worktree` owns that.

## Orchestration level: above agents and teammates

This skill launches a separate top-level Claude Code process, not an Agent-tool subagent and not a teammate inside the caller's team. The hierarchy is: user → independent interactive sessions (this skill) → each session's own agents and teammates. An iTerm window groups a work track; tabs hold the independent sessions in that track. A mixed window is just a container, not a team.

Each launched session has its own conversation, context, lifecycle, permission decisions and worktree. It can act as a lead and use agents, teammates or review skills within its assigned scope under its own instructions. Closing or compacting the originating session does not close it. Cross-session coordination uses ListAgents/SendMessage and explicit handoff briefs; neither conversation context nor approvals are implicitly inherited.

Choose this level when the user wants a separately visible, independently managed workstream they can visit and continue. Use Agent or teammates for bounded internal work inside the current session instead. Do not silently substitute one level for the other. The launcher does not itself authorize a multi-agent workflow or create an agent team.

## Resolve task and owner

Read the current conversation. Extract the repository, bounded task, session name, worktree name, model, and existing collaborators. Run ListAgents: if the work already has an owner, use SendMessage instead of launching a duplicate. A request to coordinate two tasks does not transfer a task another session already owns.

Use the model the user named; otherwise default to `claude-opus-5-5`. Do not set effort or permission flags unless the user requested them for the new session. Never add bypass permissions on your own, or route a denied operation to the child.

Always launch from the target repository's main checkout root, even when the work will happen in a worktree. Verify the root with `git rev-parse --show-toplevel`; do not launch from a subdirectory or `cd` into a pre-created worktree before starting Claude. The harness initializes project memory and other directory-scoped context from the launch location; changing cwd later is not a substitute for starting in the right repository.

Pick a short, descriptive session name (`fix: etcd replicas schema (#5445)`). Pass the absolute main checkout path as `--repo`; pass `--worktree` a unique short slug such as `fix-etcd-replicas-5445`, not a path. The launcher accepts 1–64 ASCII letters, digits, underscores or hyphens, starting with a letter or digit; this is a conservative launcher-safe subset, not a claim about the full CLI grammar. By default Claude creates the worktree at `<repo>/.claude/worktrees/<slug>`. If placement outside the repository is needed, stop and verify supported configuration separately; an absolute `--worktree` value does not select that location.

Explicitly instruct the new session to immediately switch its working directory to the created worktree, verify its path and branch, and do all edits and checks there. It must not continue running commands in the main checkout. Do not reuse another session's worktree. For an existing PR, also name the intended base/head: a fresh worktree may start from main rather than the PR head.

## Pick the window by track

Inspect the windows before choosing. Script paths below are relative to this skill's directory; resolve them from its loaded base directory, not the caller's cwd.

```bash
uv run --with iterm2 python scripts/launch.py list
```

The snapshot contains window IDs, tab/session IDs, titles and working directories. Combine it with ListAgents and the conversation; do not inspect terminal scrollback or secrets to infer a track.

1. Follow an explicit user choice of window.
2. If the task belongs to an existing track, put the new tab in that track's window, identified by its lead and collaborating sessions. A track can span several repositories; matching repository paths alone is not enough.
3. Use `--window current` only if the caller's window is actually that track. This resolves the caller from `ITERM_SESSION_ID`, not the window currently in focus. Focus can change while tools run.
4. A mixed window (tracking, unrelated networking, reviews, miscellaneous tasks) is not evidence that the new task belongs there. Find a matching track elsewhere, or create a new window for the new track with `--window new`.
5. Ask one concrete question only if several windows plausibly own the same track and context cannot distinguish them. Otherwise choose and state the reason briefly.

Use the fresh `window_id` for another existing window. If it disappears, inspect again; never silently fall back to the focused window. Do not move, rename or close pre-existing tabs/windows to organize them unless asked.

## Brief the session

Write the task to a UTF-8 prompt file outside the repository. Do not copy, summarize or restate user or project `CLAUDE.md` files in the brief, or ask the new session to read them again: the harness loads them at startup. The same applies to repository instructions already loaded by the harness. Repeating standing rules makes briefs longer and creates stale competing copies. Include task-specific context and authorization, not a second development policy.

Use a short prompt-file path without `!`; bash 3.2 performs history expansion inside the command substitution. The launcher rejects typed commands of 1024 UTF-8 bytes or more, so keep the repository path, session name and prompt-file path reasonably short.

Include only the context needed to execute:

- First action when `--worktree` is used: switch to the created worktree immediately, verify cwd/branch/base against the task, and use that path for all subsequent commands. Keep the main checkout untouched.
- Goal and issue/PR URL, expected result and scope boundaries.
- Files worth reading and established evidence, not a preselected root cause when investigation is still open.
- Pointers to relevant task history or specialized instructions not already in the new session's startup context. The caller's missing repository context is a reason to launch there, not to paste that context's standing policies into the brief.
- Existing owners/collaborators and which work not to duplicate; use exact live names for SendMessage.
- Actual authorization boundaries: implementation vs investigation, publishing, PR creation, merging. A request to spawn is not permission to publish or merge.
- Task-specific acceptance criteria and checks that are not already prescribed by loaded instructions. Do not repeat global testing, review-gate, signing, commit or language rules from user and project instructions.
- Who receives progress/results. When tracking owns the board, the child reports back and does not edit cards independently.

Do not put credentials in the prompt or command. The brief reaches the `claude` command line and remains visible in process arguments. Keep user-supplied quotes, shell metacharacters and newlines literal through the launcher; do not interpolate them into a shell script yourself.

## Sessions nobody sits in front of

Pass `--unattended` when no person will be watching the new tab, as with a worker led by another session. It sets `CCC_UNATTENDED=1` through the `env` setting of the launched session, so the marker reaches the session and the teammates it spawns in split panes. The hook this plugin ships then refuses every permission prompt in that session and tells the model to rewrite the call or report to its manager. The flag grants nothing. Leave it out when the user intends to work in the tab.

Only permission prompts are refused. A question to the user or a plan waiting for approval still stops the session without a message to anyone; `/iterm:session-watch` finds it and answers it.

## Launch and verify

```bash
uv run --with iterm2 python scripts/launch.py start \
  --repo /absolute/path/to/repo \
  --name 'test: Talos version fixtures (#5456)' \
  --model claude-opus-5-5 \
  --worktree test-talos-fixtures-5456 \
  --prompt-file /absolute/path/to/brief.txt \
  --window '<fresh window_id>'
```

Use `--dry-run` to validate arguments and print the safely quoted command without connecting to iTerm or launching anything. The launcher creates an unselected new tab in an existing window and suppresses input broadcast. A new window may become focused as part of iTerm's normal window creation.

`status: command_sent` proves only that iTerm received the command. Verify a new session appears in ListAgents, preferably its acknowledgement of the brief. If it does not, inspect the new tab's title/path once and report that startup is unconfirmed; do not spawn another duplicate. On API authorization failure, ask the user to approve iTerm's Python API access; do not fall back to AppleScript keystrokes or alter settings automatically. If Claude reports `Workspace trust not yet accepted` when creating a worktree, stop: ask the user to run `claude` in the repository root, accept the trust dialog and exit. Retry the worktree launch only after their confirmation, preferably in the new tab already created if it is confirmed idle. Never pre-approve trust by editing settings or bypassing the dialog.

Report the name, model, worktree and chosen window/track briefly. Keep the created session ID for follow-up. Remove only your own throwaway prompt files after acknowledgement, never the child's worktree or session.

## Checks for changes to this skill

```bash
python3 -m unittest discover --start-directory tests
```

These tests do not create terminals or call Claude. For a live read-only check, run `list`. Do not launch billable test sessions unless the user approved them. Use `evals/evals.json` for dry-run reasoning cases; evaluate placement, ownership and permission boundaries without actually executing a launch.
