#!/usr/bin/env python3
"""Exit as soon as one of the given Claude Code sessions needs somebody to look.

A session needs that when it has been waiting on a prompt for too long, or when it is
no longer listed.

Exit codes: 0 findings printed (or --once finished), 1 the session listing keeps
failing, 2 bad arguments or none of the sessions is listed, 3 timeout, nothing found.
"""

import argparse
import json
import math
import os
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

EXIT_TIMEOUT: int = 3
LISTING_TIMEOUT_SECONDS: float = 30
MAX_LISTING_FAILURES: int = 3


class ListingError(Exception):
    """The session listing could not be read, so nothing is known about sessions."""


@dataclass(frozen=True)
class Session:
    """One row of `claude agents --json`; a field the row lacks is None."""

    session_id: str | None = None
    short_id: str | None = None
    name: str | None = None
    pid: int | None = None
    kind: str | None = None
    cwd: str | None = None
    status: str | None = None
    waiting_for: str | None = None
    state: str | None = None

    @property
    def waiting(self) -> bool:
        return self.status == "waiting" or self.state == "blocked"


@dataclass(frozen=True)
class Finding:
    kind: Literal["waiting", "stuck", "gone"]
    session: Session
    waited_seconds: int | None = None

    def to_json(self) -> str:
        session = self.session
        fields: dict[str, str | int | None] = {
            "finding": self.kind,
            "sessionId": session.session_id,
            "id": session.short_id,
            "name": session.name,
            "pid": session.pid,
            "kind": session.kind,
            "cwd": session.cwd,
        }
        if self.kind != "gone":
            fields["waitingFor"] = session.waiting_for
            fields["state"] = session.state
        fields["waitedSeconds"] = self.waited_seconds
        present = {name: value for name, value in fields.items() if value is not None}
        return json.dumps(present, ensure_ascii=False)


def parse_listing(text: str) -> list[Session]:
    try:
        entries: object = json.loads(text)
    except ValueError as error:
        raise ListingError(f"claude agents --json is not JSON: {error}") from error
    if not isinstance(entries, list):
        raise ListingError("claude agents --json did not print a list")
    sessions = [parse_session(entry) for entry in entries]
    # Without this a renamed field would read as sessions that never wait.
    if sessions and not any(s.status or s.state for s in sessions):
        raise ListingError("claude agents --json reports neither status nor state")
    return sessions


def parse_session(entry: object) -> Session:
    if not isinstance(entry, dict):
        raise ListingError(f"claude agents --json listed a non-object: {entry!r}")

    def text(field: str) -> str | None:
        value: object = entry.get(field)
        if value is None or isinstance(value, str):
            return value
        raise ListingError(f"claude agents --json: {field} is not a string: {value!r}")

    pid: object = entry.get("pid")
    if pid is not None and not isinstance(pid, int):
        raise ListingError(f"claude agents --json: pid is not a number: {pid!r}")
    return Session(
        session_id=text("sessionId"),
        short_id=text("id"),
        name=text("name"),
        pid=pid,
        kind=text("kind"),
        cwd=text("cwd"),
        status=text("status"),
        waiting_for=text("waitingFor"),
        state=text("state"),
    )


def list_sessions() -> list[Session]:
    command = ["claude", "agents", "--json"]
    try:
        done = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=True,
            timeout=LISTING_TIMEOUT_SECONDS,
        )
    except subprocess.CalledProcessError as error:
        raise ListingError(f"{error}: {error.stderr}") from error
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ListingError(str(error)) from error
    return parse_listing(done.stdout)


def list_other_sessions() -> list[Session]:
    """List every session except the one running this script."""
    own_id = os.environ.get("CLAUDE_CODE_SESSION_ID")
    own_pid = os.environ.get("CLAUDE_PID")
    return [
        session
        for session in list_sessions()
        if (session.session_id is None or session.session_id != own_id)
        and (session.pid is None or str(session.pid) != own_pid)
    ]


def index(sessions: list[Session], tracked: frozenset[str]) -> dict[str, Session]:
    # One conversation can be open in two processes; a waiting one must not be hidden.
    ordered = sorted(sessions, key=lambda s: s.waiting)
    return {s.session_id: s for s in ordered if s.session_id in tracked}


def watch(
    sample: Callable[[], list[Session]],
    tracked: frozenset[str],
    listed: dict[str, Session],
    *,
    interval: float,
    threshold: float,
    timeout: float,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> list[Finding]:
    """Return the first findings about the tracked sessions, or [] after the timeout.

    `listed` holds the tracked sessions already seen; one of them missing from a sample
    is gone, while a tracked session that was never seen may still be starting.
    """
    deadline = clock() + timeout
    waiting_since: dict[tuple[str, str | None], float] = {}
    failures = 0
    while True:
        sessions: dict[str, Session] | None = None
        try:
            sessions = index(sample(), tracked)
            failures = 0
        except ListingError:
            failures += 1
            if failures >= MAX_LISTING_FAILURES:
                raise
        now = clock()
        if sessions is not None:
            gone = [
                Finding("gone", session)
                for session_id, session in listed.items()
                if session_id not in sessions
            ]
            # A changed reason means the previous prompt was answered.
            waits = {(i, s.waiting_for): s for i, s in sessions.items() if s.waiting}
            waiting_since = {key: waiting_since.get(key, now) for key in waits}
            stuck = [
                Finding("stuck", waits[key], int(now - since))
                for key, since in waiting_since.items()
                if now - since >= threshold
            ]
            if gone or stuck:
                return gone + stuck
            listed = sessions
        if now >= deadline:
            return []
        sleep(min(interval, deadline - now))


def positive_seconds(text: str) -> float:
    value = float(text)
    if not (value > 0 and math.isfinite(value)):
        raise argparse.ArgumentTypeError("must be a positive number of seconds")
    return value


def session_ids(text: str) -> list[str]:
    ids = [part.strip() for part in text.split(",")]
    if not all(ids):
        raise argparse.ArgumentTypeError("must be a session id or a comma-separated list")
    return ids


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Wait until one of the given Claude Code sessions is stuck on a "
        "prompt or gone, print it as JSON and exit."
    )
    parser.add_argument(
        "--session-id",
        action="extend",
        type=session_ids,
        default=[],
        help="session to track; repeatable or comma-separated, required without --once",
    )
    parser.add_argument(
        "--interval",
        type=positive_seconds,
        default=15,
        help="seconds between polls (default: 15)",
    )
    parser.add_argument(
        "--threshold",
        type=positive_seconds,
        default=180,
        help="seconds of continuous waiting that count as stuck (default: 180)",
    )
    parser.add_argument(
        "--timeout",
        type=positive_seconds,
        default=3600,
        help="give up after this many seconds with exit code 3 (default: 3600)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="print every session waiting right now and exit",
    )
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    tracked = frozenset[str](args.session_id)
    if not args.once and not tracked:
        parser.error("--session-id is required: list the sessions you lead")
    if not args.once and args.threshold > args.timeout:
        parser.error("--threshold exceeds --timeout, so no wait could ever count")

    try:
        sessions = list_other_sessions()
        listed = index(sessions, tracked)
        unlisted = ", ".join(sorted(tracked - listed.keys()))
        if unlisted:
            print(
                f"not listed, or the calling session itself: {unlisted}",
                file=sys.stderr,
            )
        if tracked and not listed:
            parser.error("none of the given sessions can be watched")
        if args.once:
            candidates = list(listed.values()) if tracked else sessions
            findings = [Finding("waiting", s) for s in candidates if s.waiting]
        else:
            findings = watch(
                list_other_sessions,
                tracked,
                listed,
                interval=args.interval,
                threshold=args.threshold,
                timeout=args.timeout,
            )
    except ListingError as error:
        sys.exit(f"cannot list sessions: {error}")

    for finding in findings:
        print(finding.to_json())
    if not findings and not args.once:
        print(f"nothing stuck or gone within {args.timeout:g} s", file=sys.stderr)
        return EXIT_TIMEOUT
    return 0


if __name__ == "__main__":
    sys.exit(main())
