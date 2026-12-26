---
name: wake-up-neo
description: "Bring back the Claude Code sessions that were open when the machine crashed, lost power, or was force-rebooted: find the sessions that never exited cleanly, group them into work tracks, and reopen each track as a fullscreen iTerm2 window with one tab per session via `claude --resume`. TRIGGER: the user says the laptop died, rebooted, or lost power and wants the open sessions back, or asks to restore, resurrect, or reopen the sessions or terminal layout from before a crash. DO NOT TRIGGER for resuming one known session (that is `claude --resume`), or on a terminal other than iTerm2 on macOS."
allowed-tools: Bash, Read, Write
---

Restore the Claude Code sessions that an unplanned shutdown killed, laid out as one iTerm2 window per work track.

Requirements: macOS, iTerm2 with the Python API enabled (Settings → General → Magic → Enable Python API), and `uv` on `PATH`. Script paths below are relative to this skill's directory.

## 1. Find the killed sessions

```bash
python3 scripts/find_sessions.py
```

The script prints a JSON array. A session is listed when its transcript was last written before the current boot, the user typed into it, no running process owns it now, and it either lacks a normal-exit marker or received one within five minutes before boot. Shutdown can write the same markers as a normal exit, so the second group is reported with `ambiguous_clean_exit: true` instead of being dropped. Sessions that are already resumed drop out, so a second run after a partial restore lists only what is still missing. A session whose transcript exists in more than one project folder, as when a worktree session was resumed from the repository root, is listed once and judged by its newest copy. Teammates of a lead session have no prompts typed by the user and are not listed; the lead decides whether to respawn them.

`--days N` widens or narrows how far before the boot to look (default 14).

`unattended` is the `CCC_UNATTENDED` value this plugin recorded for the session, `1` or `agents`, and `null` when there is no usable record. The `command` of a marked session already passes the marker back, so this plugin's hook goes on refusing permission prompts there: whoever raises them under `1`, and those of subagents and in-process teammates under `agents`. The record is updated at every session start the plugin's hook sees, so a start without the plugin leaves it as it was.

Three things the script cannot know, and you must judge:

- `ambiguous_clean_exit: true` means the transcript has a normal-exit marker from the five minutes before boot. Shutdown writes the same marker, so do not discard the session on that basis. An explicit `/exit` in `last_prompt` shows that the user closed the session deliberately; leave it out, and otherwise keep the candidate. The window measures to boot rather than shutdown, so a delayed power-on can still leave such sessions filtered.
- `idle_hours_before_boot` is the gap between the session's last write and the boot. A session with a small gap was most likely open. A large gap means either an idle tab left open for days or a session killed some earlier way (a closed tab, an earlier crash). Treat a large-gap session as open only when it visibly belongs to a track of sessions that were open — a named worker of a coordinator session that is itself being restored. Otherwise leave it out and list it in the report.
- A one-shot session whose only turn finished has nothing to return to. Leave it out and list it in the report.

## 2. Group into tracks

One window per track, one tab per session. Group by what the work is, not by repository: a coordinator session and the workers it drives belong together even when they live in different repositories, and two unrelated sessions in one repository do not. Use `title`, `first_prompt`, `last_prompt`, and `root`; when those are not enough, read the tail of the transcript. Put the coordinator or the most active session first in its window. Sessions that fit no track share one last window.

When the user described the layout they expect, follow it.

## 3. Open the windows

Write the plan as a JSON array of windows, each an array of the `command` strings exactly as the script printed them, and pass it to the opener:

```bash
uv run --script scripts/open_windows.py plan.json
```

Each window opens fullscreen. The `command` runs `claude --resume <id>` from the root of the repository the session was started in, or from the launch directory itself when that is outside any repository. A session started in a worktree is resumed from the repository root as well: it is found from there, and returns to its worktree by itself if it was working there. In a submodule or a worktree of a bare repository the script uses the launch directory. The script takes that repository from the first working directory the transcript records, not the last, because a later `cd` can leave a long-lived session in an unrelated directory such as a memory or plugin cache folder.

The user asked for the sessions back, so open the windows without a confirmation round; a wrongly opened tab costs one keystroke to close.

## 4. Verify and report

Each resumed session registers itself in `sessions/*.json` under the Claude Code config directory within a few seconds. Compare the `sessionId` values there with the plan, and report:

- the windows and their tabs, by title, naming the ones that came back unattended: with `1` nobody is expected to watch the tab, with `agents` the session's own prompts still wait for a person;
- sessions in the plan that did not register;
- sessions left out, each with its `command`, and why.
