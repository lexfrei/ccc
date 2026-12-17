# iterm

Manage independent Claude Code sessions in iTerm2. The plugin bundles `wake-up-neo` for restoring sessions after an unplanned shutdown and `iterm-session` for launching new top-level sessions in named worktrees.

## Installation

```bash
/plugin marketplace add lexfrei/ccc
/plugin install iterm@claude-code-companions
```

### Upgrading from wake-up-neo

This plugin was previously published as `wake-up-neo`. The marketplace renames map migrates an installed copy automatically on Claude Code v2.1.193 or later; on older versions run `/plugin install iterm@claude-code-companions` once. The skill invocation changed from `/wake-up-neo:wake-up-neo` to `/iterm:wake-up-neo`.

Requirements: macOS with a POSIX-compatible shell, iTerm2 with the Python API enabled (Settings → General → Magic → Enable Python API), and [uv](https://docs.astral.sh/uv/) on `PATH`.

## Skills

### wake-up-neo

Invoke with `/iterm:wake-up-neo`, or say that the laptop died and the sessions should come back. It finds the sessions that never exited cleanly, groups them into work tracks, and reopens each track as a fullscreen iTerm2 window with one tab per session.

The workflow:

1. `scripts/find_sessions.py` lists candidate sessions that were last written before the current boot, have prompts typed by the user, and are not owned by a running process. A normal exit appends `last-prompt` and `cost-state` entries, but shutdown can append them too. The script therefore treats those markers as a clean exit only when they predate boot by more than five minutes; a marker inside that window is reported with `ambiguous_clean_exit: true`. The window measures time to boot, so a delayed power-on or long OS update can still hide shutdown-closed sessions. Teammate sessions are skipped. A session id with transcripts in several project folders is listed once, judged by its newest copy. `claude --resume` started from the root can still open an older copy: it prefers the copy in the root's project folder even when a worktree copy is newer, and with copies in two worktree folders it was seen loading the older one.
2. Claude groups the sessions into tracks by what the work is: a coordinator and its workers go into one window even across repositories.
3. `scripts/open_windows.py` opens one fullscreen window per track through the iTerm2 Python API and runs `cd <repository root> && claude --resume <id>` in each tab, or `cd <launch directory>` for a session started outside any repository.
4. Claude checks that each session registered itself, and lists what it left out and why.

The clean-exit markers and the copy `claude --resume` loads are observations of Claude Code's behavior, not a documented contract. The markers were verified on Claude Code 2.1.327 and the copy on 2.1.347. `CLEAN_EXIT` defines the markers, and `CLEAN_EXIT_BOOT_WINDOW_SECONDS` defines the shutdown ambiguity window in `find_sessions.py`.

The scripts run on their own from the plugin directory:

```bash
python3 skills/wake-up-neo/scripts/find_sessions.py --days 7
echo '[["cd ~/src/app && claude --resume <id>"]]' | uv run --script skills/wake-up-neo/scripts/open_windows.py
python3 skills/wake-up-neo/scripts/test_find_sessions.py
```

### iterm-session

Invoke with `/iterm:iterm-session`, or ask to start a task in a new iTerm session. The skill launches an independent interactive Claude Code process in a new tab, with an explicit model, repository root, worktree and task brief. It groups tabs by work track and does not substitute a child session for an in-process agent or teammate.

The launcher can inspect existing windows or print a launch command without starting anything:

```bash
uv run --with iterm2 python skills/iterm-session/scripts/launch.py list
uv run --with iterm2 python skills/iterm-session/scripts/launch.py start --repo /absolute/repo --name 'fix: example' --worktree fix-example --prompt-file /absolute/brief.txt --window new --dry-run
python3 -m unittest discover --start-directory skills/iterm-session/tests
```

The unit tests do not create terminals or call Claude. `evals/evals.json` contains dry-run reasoning cases for placement, ownership and permission boundaries.
