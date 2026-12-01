# wake-up-neo

Restores the Claude Code sessions that were open when the machine crashed, lost power, or was force-rebooted. It finds the sessions that never exited cleanly, groups them into work tracks, and reopens each track as a fullscreen iTerm2 window with one tab per session.

## Installation

```bash
/plugin marketplace add lexfrei/ccc
/plugin install wake-up-neo@claude-code-companions
```

Requirements: macOS, iTerm2 with the Python API enabled (Settings → General → Magic → Enable Python API), and [uv](https://docs.astral.sh/uv/) on `PATH`.

## Skills

### wake-up-neo

Invoke with `/wake-up-neo:wake-up-neo`, or say that the laptop died and the sessions should come back.

The workflow:

1. `scripts/find_sessions.py` lists the sessions that were killed. A normal exit appends `last-prompt` and `cost-state` entries to the end of a transcript, and a killed process never writes them. The script reports sessions that lack that ending, were last written before the current boot, have prompts typed by the user, and are not owned by a running process. Teammate sessions are skipped.
2. Claude groups the sessions into tracks by what the work is: a coordinator and its workers go into one window even across repositories.
3. `scripts/open_windows.py` opens one fullscreen window per track through the iTerm2 Python API and runs `cd <repository root> && claude --resume <id>` in each tab.
4. Claude checks that each session registered itself, and lists what it left out and why.

The clean-exit marker is an observation about the transcript format, not a documented contract. It was verified on Claude Code 2.1.327; if a later version changes what an exit writes, `CLEAN_EXIT` in `find_sessions.py` is the one place to update.

Both scripts run on their own, from the plugin directory:

```bash
python3 skills/wake-up-neo/scripts/find_sessions.py --days 7
echo '[["cd ~/src/app && claude --resume <id>"]]' | uv run --script skills/wake-up-neo/scripts/open_windows.py
python3 skills/wake-up-neo/scripts/test_find_sessions.py
```
