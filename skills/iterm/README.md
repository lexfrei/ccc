# iterm

Manage independent Claude Code sessions in iTerm2. The plugin bundles `wake-up-neo` for restoring sessions after an unplanned shutdown, `iterm-session` for launching new top-level sessions in named worktrees, `session-watch` for noticing and answering sessions stuck on a prompt, and `phoenix` for restarting the current session in a fresh tab. It also ships hooks that refuse permission prompts in sessions marked as unattended and record that marker for a later restore.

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

A session with a [recorded unattended marker](#restoring-the-marker) is listed with that value in its `unattended` field, and its `command` passes the marker back through `--settings`. For any other session the field is `null` and the command is plain `claude --resume`.

The clean-exit markers and the copy `claude --resume` loads are observations of Claude Code's behavior, not a documented contract. The markers were verified on Claude Code 2.1.327 and the copy on 2.1.347. `CLEAN_EXIT` defines the markers, and `CLEAN_EXIT_BOOT_WINDOW_SECONDS` defines the shutdown ambiguity window in `find_sessions.py`.

The scripts run on their own from the plugin directory:

```bash
python3 skills/wake-up-neo/scripts/find_sessions.py --days 7
echo '[["cd ~/src/app && claude --resume <id>"]]' | uv run --script skills/wake-up-neo/scripts/open_windows.py
python3 skills/wake-up-neo/scripts/test_find_sessions.py
```

### iterm-session

Invoke with `/iterm:iterm-session`, or ask to start a task in a new iTerm session. The skill launches an independent interactive Claude Code process in a new tab, with an explicit model, repository root, worktree and task brief. It groups tabs by work track and does not substitute a child session for an in-process agent or teammate.

`--unattended` marks a session nobody will sit in front of: it sets `CCC_UNATTENDED=1` through the session's `env` setting, which reaches the session and the teammates it spawns in split panes. The [hooks below](#unattended-sessions) act on that marker.

The launcher can inspect existing windows or print a launch command without starting anything:

```bash
uv run --with iterm2 python skills/iterm-session/scripts/launch.py list
uv run --with iterm2 python skills/iterm-session/scripts/launch.py start --repo /absolute/repo --name 'fix: example' --worktree fix-example --prompt-file /absolute/brief.txt --window new --dry-run
python3 -m unittest discover --start-directory skills/iterm-session/tests
```

The unit tests do not create terminals or call Claude. `evals/evals.json` contains dry-run reasoning cases for placement, ownership and permission boundaries.

### session-watch

Invoke with `/iterm:session-watch`, or ask which sessions are waiting or what is on another session's screen. It is meant for a session that leads others: a worker stuck on a permission prompt or a question sends no message, so something has to look.

- `scripts/watch.py` polls `claude agents --json` for an explicit list of session ids and exits as soon as one of them has been waiting for the threshold, 180 seconds by default, or has left the listing. Run in the background, its exit wakes the session that started it. The list is mandatory, so two sessions leading separate groups of workers never both answer the same prompt. `--once` lists the sessions waiting right now and needs no list.
- `scripts/tab.py` finds the iTerm2 tab of a session by its terminal, prints the screen, or types an answer. It refuses to type unless the session is waiting on a prompt and the screen is still the one you read. `--force` lifts the first condition and allows leaving out the screen id; an id that is given is always checked.

```bash
python3 skills/session-watch/scripts/watch.py --session-id <sessionId> --threshold 180 --timeout 3600
uv run --script skills/session-watch/scripts/tab.py screen --session-id <sessionId>
uv run --script skills/session-watch/scripts/tab.py send --session-id <sessionId> --screen <id> --key 2
python3 skills/session-watch/scripts/test_watch.py
python3 skills/session-watch/scripts/test_tab.py
```

The listing covers interactive and background sessions. Agent-team teammates in split panes are not in it. The session fields were verified on Claude Code 2.1.355.

### phoenix

Invoke with `/iterm:phoenix`, or ask the session to restart itself. It is for a session whose process has gone wrong or stale while the conversation is worth keeping: a lost messaging socket, an old Claude Code version still running after an update, plugins, settings or MCP servers that load only at startup. `scripts/rise.py` opens a tab directly to the right of the caller's, types a command into it, and closes the caller's tab. The command changes to `<root>`, sleeps for the delay, waits until the old process is gone, and only then runs `claude --resume <session id>`, so a tab that fails to close leaves the new one waiting instead of putting two processes on one transcript. `--delay` takes whole seconds and defaults to 5.

- The session id and the process to wait for come from `CLAUDE_CODE_SESSION_ID` and `CLAUDE_PID`, which Claude Code 2.1.358 sets for the commands a session runs, and the tab from `ITERM_SESSION_ID`, which iTerm2 sets. The script refuses to act without any of them.
- `ITERM_SESSION_ID` is inherited, so under tmux or screen it names the tab the server was started in. The script compares the terminal of the Claude process with the terminal of that tab and closes nothing when they differ.
- `<root>` follows the `wake-up-neo` rule: the root of the repository the session was started in, or the launch directory itself outside any repository. If that directory no longer exists, the script refuses. On Claude Code 2.1.358 an interactive `claude --resume` from the root opened a session started in a subdirectory of the repository and one started with `--worktree` whose worktree had since been removed.
- A session whose transcript exists in more than one project folder is refused. `claude --resume` can load a copy other than the newest, as described under `wake-up-neo`, and here the live session would already be closed.
- A `CCC_UNATTENDED` marker in the session's environment is passed back through `--settings`, and a `CLAUDE_CONFIG_DIR` set for the session is set for the resumed one. No other launch flag is carried over, and the new tab starts from its own shell environment, so a variable exported by hand in the old tab is gone.
- The whole tab is closed, so background commands and teammates in its split panes die with it and are not restored.
- If the caller's tab is not found, is on another terminal, or iTerm2 creates no new tab, nothing is closed.

```bash
uv run --script skills/phoenix/scripts/rise.py --dry-run
python3 skills/phoenix/scripts/test_rise.py
```

## Unattended sessions

The plugin installs a `PermissionRequest` hook, `scripts/unattended_deny.py`. It acts only in a session whose environment has `CCC_UNATTENDED` set to one of two values, and does nothing otherwise:

| Value | Refuses |
| --- | --- |
| `1` | Every permission prompt in the session |
| `agents` | Only prompts raised by subagents and in-process teammates; the lead's own prompts stay on screen |

A refused call returns a message to the model: nobody is watching, do not retry the same call, name removal targets literally, and report to the manager if the action needs a human decision. The dialog may flash on screen before it closes.

`iterm-session` sets the first value with `--unattended`. For a session you start yourself, pass it through the settings, because a variable exported in the shell does not reach a teammate running in its own split pane:

```bash
claude --settings '{"env":{"CCC_UNATTENDED":"1"}}'
```

`agents` recognizes a subagent or teammate by the `agent_id` in the hook input. A teammate in its own iTerm2 split pane has none, so combine this value with `--teammate-mode in-process`.

These prompts stay on screen, and `session-watch` is what catches them in a session you lead:

- `AskUserQuestion` and `ExitPlanMode` raise the same event but ask a person for an answer, so the hook leaves them alone under either value. If another plugin takes over plan approval and shows the plan elsewhere, no permission request is raised at all, and the session waits inside that tool.
- According to the Claude Code documentation, the hook is not consulted for sandbox network prompts, and MCP input requests and the folder-trust dialog can still wait. This was not tested.

Hook input that is empty or malformed never turns into an approval: under `1` the prompt is still refused, and under `agents` it stays on screen.

The behavior was measured on Claude Code 2.1.355 with `rm -rf "$(ls -d DIR)"`, a removal whose target comes from a command substitution. Other command shapes were not tested.

```bash
python3 scripts/test_unattended_deny.py
```

### Restoring the marker

Claude Code keeps no record of how a session was launched, so a `SessionStart` hook, `scripts/unattended_mark.py`, writes one. It stores the value, `1` or `agents`, in `iterm-unattended/<session id>` under the Claude Code config directory: `CLAUDE_CONFIG_DIR`, or `~/.claude` when that is unset or empty. `wake-up-neo` reads the file when it builds the resume command.

- The file describes the last start the hook saw. A start without this plugin, or with a version older than 2.2.0, leaves the record as it was. With the hook in place, resuming a session without the marker removes its file, so a session you took over by hand stays attended after the next crash.
- The hook runs on every `SessionStart` source. On Claude Code 2.1.355 `--resume` kept the session id, while `/clear` and `--fork-session` started a new one, which got its own file.
- An error never fails a start. If the file cannot be written or removed, the session runs as usual and the record may be missing or out of date.
- Only the marker is restored, not the other launch flags. For a session marked `agents`, add `--teammate-mode in-process` to the resume command by hand if it is not your default.
- Files of sessions that are gone stay in place. Each holds at most 6 bytes, and nothing reads one unless `wake-up-neo` finds that session again.

```bash
python3 scripts/test_unattended_mark.py
```

## Type checks and linting

The hooks and the Python files of `session-watch`, `iterm-session` and `phoenix` pass these commands, run from the plugin directory. `phoenix` imports from `find_sessions.py`, which is not strict yet, so imported modules are resolved but not reported on:

```bash
uvx mypy --strict scripts/*.py
uvx --with iterm2 mypy --strict skills/session-watch/scripts/*.py
uvx --with iterm2 mypy --strict skills/iterm-session/scripts/*.py skills/iterm-session/tests/*.py
MYPYPATH=skills/wake-up-neo/scripts:skills/session-watch/scripts uvx --with iterm2 mypy --strict --follow-imports=silent skills/phoenix/scripts/*.py
uvx ruff check --isolated --line-length 100 --select E,F,W,I,B,UP,SIM,RUF,ANN scripts skills/session-watch skills/iterm-session skills/phoenix
uvx ruff format --isolated --line-length 100 --check scripts skills/session-watch skills/iterm-session skills/phoenix
```
