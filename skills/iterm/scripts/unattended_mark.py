#!/usr/bin/env python3
"""SessionStart hook: record whether the session was started unattended, for a later resume."""

import json
import os
import re
import stat
import sys
import time
from pathlib import Path
from typing import Final

ALLOWED: Final[frozenset[str]] = frozenset({"1", "agents"})
SESSION_ID: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}")
PRUNE_AFTER_SECONDS: Final[int] = 30 * 24 * 60 * 60


def read_input() -> bytes:
    # Python sets sys.stdin to None when the descriptor is closed.
    if sys.stdin is None:
        return b""
    try:
        return sys.stdin.buffer.read()
    except OSError:
        return b""


def parse_session_id(raw: bytes) -> str:
    """The id is used as a file name, so anything but a plain id comes back empty."""
    try:
        event: object = json.loads(raw)
    except (ValueError, RecursionError):
        return ""
    if not isinstance(event, dict):
        return ""
    session_id: object = event.get("session_id")
    if not isinstance(session_id, str) or not SESSION_ID.fullmatch(session_id):
        return ""
    return session_id


def config_dir() -> Path:
    # wake-up-neo's find_sessions.py reads the same directory, and gets no plugin variables.
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def record(state: Path, session_id: str, marker: str) -> None:
    # A session that cannot be recorded still has to start.
    try:
        if marker in ALLOWED:
            state.mkdir(exist_ok=True)
            (state / session_id).write_text(marker)
        else:
            (state / session_id).unlink(missing_ok=True)
    except OSError:
        pass


def transcript_ids(projects: Path) -> set[str]:
    """Raises OSError if a directory cannot be listed: an unseen transcript is not a missing one."""
    ids: set[str] = set()
    for project in projects.iterdir():
        try:
            names = os.listdir(project)
        except NotADirectoryError:
            continue
        ids.update(name[: -len(".jsonl")] for name in names if name.endswith(".jsonl"))
    return ids


def is_outdated(path: Path, now: float) -> bool:
    try:
        status = path.lstat()
    except OSError:
        return False
    return stat.S_ISREG(status.st_mode) and now - status.st_mtime > PRUNE_AFTER_SECONDS


def prune(config: Path, current: str, now: float) -> None:
    """Remove old records of sessions without a transcript, which wake-up-neo cannot find."""
    state = config / "iterm-unattended"
    try:
        # The names are too ordinary to delete by in a directory the link may point at.
        if state.is_symlink():
            return
        outdated = [
            path
            for path in state.iterdir()
            if path.name != current and SESSION_ID.fullmatch(path.name) and is_outdated(path, now)
        ]
        if not outdated:
            return
        known = transcript_ids(config / "projects")
        for path in outdated:
            if path.name not in known:
                path.unlink(missing_ok=True)
    except OSError:
        pass


def main() -> None:
    session_id = parse_session_id(read_input())
    if not session_id:
        return
    try:
        config = config_dir()
    except RuntimeError:
        return
    record(config / "iterm-unattended", session_id, os.environ.get("CCC_UNATTENDED", ""))
    prune(config, session_id, time.time())


if __name__ == "__main__":
    main()
