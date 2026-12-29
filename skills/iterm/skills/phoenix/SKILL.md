---
name: phoenix
description: "Restart the current Claude Code session in place: open an iTerm2 tab to the right of this one, close this tab, and resume the same session in the new tab after a short delay via `claude --resume`. Meant for a session whose own process has gone wrong or stale while the conversation is worth keeping: a lost messaging socket, an outdated Claude Code version still running after an update, plugins, settings or MCP servers that load only at startup. TRIGGER: the user asks to restart, relaunch, reload or respawn this session, says that something is off with the session itself and a fresh process should fix it, or says «феникс», «перезапусти сессию», «переродись». DO NOT TRIGGER for bringing sessions back after a crash (wake-up-neo), for launching a different session (iterm-session), or on a terminal other than iTerm2 on macOS."
compatibility: macOS, iTerm2 Python API enabled, uv, git, claude CLI, POSIX-compatible shell
---

# Restart this session in a new tab

`scripts/rise.py` restarts the session that runs it. A restart is the fix when the process is the problem and the conversation is not: the session lost its messaging socket, still runs an old Claude Code version after an update, or needs plugins, settings or MCP servers that load only at startup. The path is relative to this skill's directory; resolve it from the skill's loaded base directory, not the caller's cwd.

```bash
uv run --script scripts/rise.py --delay 5
```

The script opens a tab directly to the right of the caller's, types a command into it, and then closes the caller's tab. The command changes to `<root>`, sleeps for the delay, waits until the old process is gone, and only then runs `claude --resume <session id>`, which keeps two processes off one transcript. `--delay` takes whole seconds, 5 by default.

`<root>` is chosen the way `wake-up-neo` chooses it: the root of the repository the session was started in, or the launch directory itself outside any repository, never a worktree under `.claude/worktrees/` and never the directory a later `cd` left the session in. A session marked through `CCC_UNATTENDED` gets the same marker back through `--settings`, and a `CLAUDE_CONFIG_DIR` set for the session is set for the resumed one. No other launch flag is carried over, so a session started with `--model`, `--teammate-mode` or a permission mode comes back with the defaults. The new tab starts from its own shell environment, so a variable exported by hand in the old tab is gone as well.

## Before running it

- The call does not return: the script lives in the tab it closes. Make it the last action of the turn, and finish everything else first, including any file that still has to be written.
- Tell the user in one line that this tab is about to close and the session will reopen to its right in that many seconds.
- Everything in the tab dies with it: background commands, monitors, and teammates in its split panes. Nothing brings them back. Say so if any are running, and let the user decide.
- Run it only from the session that owns the tab. A teammate in a split pane that runs it closes its lead's tab.

`--dry-run` prints the command, the caller's iTerm2 session id and its terminal as JSON and changes nothing.

## After the restart

The resumed session shows the call to `rise.py` as interrupted, with no result. That is what success looks like. Do not run the script again on that evidence, or the session restarts in a loop. Carry on with what the user asked for next.

If the script exits with a message instead, nothing was closed: the session is outside iTerm2 or inside tmux or screen, has no transcript yet or has copies of it in several project folders, was started in a directory that is gone, or iTerm2 refused to create the tab. If the new tab sits in its wait loop, the old tab did not close; closing it by hand lets the resume proceed. Report the message. On an API authorization failure ask the user to approve iTerm2's Python API access; do not fall back to AppleScript keystrokes.

## Checks for changes to this skill

```bash
python3 scripts/test_rise.py
```

The tests use fakes for iTerm2 and close nothing. A live check closes the tab it runs in, so run one only in a throwaway session.
