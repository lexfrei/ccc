#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["iterm2"]
# ///
"""Restart the calling Claude Code session in a new iTerm2 tab to the right of its own."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "wake-up-neo" / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "session-watch" / "scripts"))

from find_sessions import UNATTENDED_VALUES, config_dir, launch_cwd, repo_root
from tab import terminal_of

if TYPE_CHECKING:
    import iterm2

DEFAULT_DELAY_SECONDS: int = 5
SESSION_ID: re.Pattern[str] = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}")


class Plan(NamedTuple):
    caller: str
    tty: str
    command: str


def build_command(
    root: str,
    session_id: str,
    delay: int,
    old_pid: int,
    unattended: str | None = None,
    config: str = "",
) -> str:
    # A tab that fails to close leaves the old process alive, and two must never share a transcript.
    wait = f"sleep {delay} && while kill -0 {old_pid} 2>/dev/null; do sleep 1; done"
    claude = f"claude --resume {session_id}"
    if config:
        claude = f"CLAUDE_CONFIG_DIR={shlex.quote(config)} {claude}"
    if unattended:
        settings = json.dumps({"env": {"CCC_UNATTENDED": unattended}}, separators=(",", ":"))
        claude += f" --settings {shlex.quote(settings)}"
    command = f"cd {shlex.quote(root)} && {wait} && {claude}"
    if any(ord(c) < 32 or ord(c) == 127 for c in command):
        raise ValueError("the command would contain terminal control characters")
    # Fresh ptys can truncate long typed lines.
    if len(command.encode("utf-8")) >= 1024:
        raise ValueError("typed command must be shorter than 1024 bytes")
    return command


def plan(delay: int) -> Plan:
    session_id = os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    if not SESSION_ID.fullmatch(session_id):
        sys.exit("CLAUDE_CODE_SESSION_ID is not a session id: run this from a Claude Code session")
    old_pid = os.environ.get("CLAUDE_PID", "")
    if not old_pid.isdecimal():
        sys.exit("CLAUDE_PID is not a process id: run this from a Claude Code session")
    caller = os.environ.get("ITERM_SESSION_ID", "")
    if not caller:
        sys.exit("ITERM_SESSION_ID is not set: this session does not run in iTerm2")
    copies = list((config_dir() / "projects").glob(f"*/{session_id}.jsonl"))
    if not copies:
        sys.exit(f"no transcript of session {session_id}: there is nothing to resume yet")
    # shortcut: every duplicated transcript is refused, because resume can load a copy other than
    # the newest; narrow it when the copy that resume picks can be told in advance.
    if len(copies) > 1:
        sys.exit(
            f"session {session_id} has transcripts in {len(copies)} project folders, and resume "
            "may open an older one: restart it by hand from the directory it is running in"
        )
    cwd = launch_cwd(copies[0])
    if not cwd:
        sys.exit("the transcript records no working directory")
    root = repo_root(cwd)
    if not Path(root).is_dir():
        sys.exit(f"the session was started in {root}, which is gone: resume it by hand")
    marker = os.environ.get("CCC_UNATTENDED")
    try:
        command = build_command(
            root,
            session_id,
            delay,
            int(old_pid),
            marker if marker in UNATTENDED_VALUES else None,
            os.environ.get("CLAUDE_CONFIG_DIR", ""),
        )
    except ValueError as error:
        sys.exit(str(error))
    return Plan(caller, terminal_of(int(old_pid))[0], command)


async def rise(app: iterm2.App, planned: Plan) -> None:
    pane = planned.caller.rsplit(":", 1)[-1]
    for window in app.terminal_windows:
        for position, old in enumerate(window.tabs):
            mine = [session for session in old.all_sessions if session.session_id == pane]
            if not mine:
                continue
            # ITERM_SESSION_ID is inherited: under tmux it names the tab the server started in.
            if await mine[0].async_get_variable("tty") != planned.tty:
                sys.exit(
                    "the iTerm2 tab named by ITERM_SESSION_ID is not the terminal of this session "
                    "(tmux or screen?); nothing was opened or closed"
                )
            try:
                new = await window.async_create_tab(index=position + 1)
            except Exception as error:
                sys.exit(f"iTerm2 did not create a tab ({error}); the current one stays open")
            session = new.current_session if new else None
            if session is None:
                sys.exit("iTerm2 did not create a tab; the current one stays open")
            await session.async_send_text(planned.command + "\n", suppress_broadcast=True)
            await old.async_close(force=True)
            return
    sys.exit("no iTerm2 tab owns this session; nothing was opened or closed")


def seconds(value: str) -> int:
    if not value.isdecimal() or int(value) < 1:
        raise argparse.ArgumentTypeError("must be a whole number of seconds, at least 1")
    return int(value)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--delay",
        type=seconds,
        default=DEFAULT_DELAY_SECONDS,
        help=f"seconds the new tab waits before resuming (default: {DEFAULT_DELAY_SECONDS})",
    )
    parser.add_argument("--dry-run", action="store_true", help="print the command, change nothing")
    args = parser.parse_args()
    planned = plan(args.delay)
    if args.dry_run:
        print(json.dumps(planned._asdict(), ensure_ascii=False))
        return
    import iterm2

    async def connected(connection: iterm2.Connection) -> None:
        app = await iterm2.async_get_app(connection)
        if app is None:
            sys.exit("iTerm2 did not return its application state")
        await rise(app, planned)

    iterm2.run_until_complete(connected)


if __name__ == "__main__":
    main()
