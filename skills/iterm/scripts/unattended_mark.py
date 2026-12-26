#!/usr/bin/env python3
"""SessionStart hook: record whether the session was started unattended, for a later resume."""

import json
import os
import re
import sys
from pathlib import Path
from typing import Final

ALLOWED: Final[frozenset[str]] = frozenset({"1", "agents"})
SESSION_ID: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}")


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


def record(session_id: str, marker: str) -> None:
    # A session that cannot be recorded still has to start.
    try:
        # wake-up-neo's find_sessions.py reads this path, and gets no plugin variables.
        config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
        state = config / "iterm-unattended"
        if marker in ALLOWED:
            state.mkdir(exist_ok=True)
            (state / session_id).write_text(marker)
        else:
            (state / session_id).unlink(missing_ok=True)
    except (OSError, RuntimeError):
        pass


def main() -> None:
    session_id = parse_session_id(sys.stdin.buffer.read())
    if session_id:
        record(session_id, os.environ.get("CCC_UNATTENDED", ""))


if __name__ == "__main__":
    main()
