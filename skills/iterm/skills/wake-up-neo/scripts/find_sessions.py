#!/usr/bin/env python3
"""List Claude Code sessions that were still open when the machine went down.

Prints a JSON array, oldest activity first. A session qualifies when its
transcript was last written before the current boot, the user typed into it,
no running process owns it now, and it either lacks a normal-exit marker or
received that marker shortly before boot.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import re
import shlex
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict

# A normal exit appends these as the transcript's final entries. Shutdown can
# append them too, so they are ambiguous when written shortly before boot.
CLEAN_EXIT: frozenset[str] = frozenset({"last-prompt", "cost-state"})
CLEAN_EXIT_BOOT_WINDOW_SECONDS: int = 5 * 60
TAIL_BYTES: int = 1_000_000
WORKTREE_MARK: str = "/.claude/worktrees/"
UNATTENDED_VALUES: frozenset[str] = frozenset({"1", "agents"})


@dataclass(frozen=True)
class Record:
    """One JSON object Claude Code wrote; a field that is absent or not a string is empty."""

    type: str
    cwd: str
    custom_title: str
    session_id: str
    display: str


class FoundSession(TypedDict):
    session_id: str
    title: str | None
    root: str
    cwd: str
    last_activity: str
    idle_hours_before_boot: float
    ambiguous_clean_exit: bool
    prompts: int
    first_prompt: str
    last_prompt: str
    unattended: str | None
    command: str


def parse_record(raw: str | bytes) -> Record | None:
    try:
        value: object = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(value, dict):
        return None

    def text(key: str) -> str:
        field: object = value.get(key)
        return field if isinstance(field, str) else ""

    return Record(
        type=text("type"),
        cwd=text("cwd"),
        custom_title=text("customTitle"),
        session_id=text("sessionId"),
        display=text("display"),
    )


def config_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def unattended_marker(config: Path, sid: str) -> str | None:
    """The CCC_UNATTENDED value the plugin's SessionStart hook recorded at the last start."""
    try:
        marker = (config / "iterm-unattended" / sid).read_text()
    except (OSError, ValueError):
        return None
    return marker if marker in UNATTENDED_VALUES else None


def boot_time() -> float:
    out = subprocess.run(
        ["sysctl", "-n", "kern.boottime"], capture_output=True, text=True, check=True
    ).stdout
    match = re.search(r"sec = (\d+)", out)
    if match is None:
        raise RuntimeError(f"unexpected kern.boottime: {out!r}")
    return float(match.group(1))


def read_tail(path: Path) -> list[Record]:
    with open(path, "rb") as handle:
        size = handle.seek(0, os.SEEK_END)
        handle.seek(max(0, size - TAIL_BYTES))
        lines = handle.read().split(b"\n")
    records = map(parse_record, lines[1:] if size > TAIL_BYTES else lines)
    return [record for record in records if record is not None]


def launch_cwd(path: Path) -> str | None:
    """The first working directory the transcript records: where the session was started."""
    # Line by line with no byte cap: a first prompt can be longer than any cap, and a cut line
    # has no cwd.
    with open(path, "rb") as handle:
        for line in handle:
            record = parse_record(line)
            if record is not None and record.cwd:
                return record.cwd
    return None


def repo_root(cwd: str) -> str:
    if WORKTREE_MARK in cwd:
        return cwd.split(WORKTREE_MARK)[0]
    git = subprocess.run(
        ["git", "-C", cwd, "rev-parse", "--path-format=absolute", "--git-common-dir"],
        capture_output=True,
        text=True,
    )
    common = git.stdout.strip()
    if git.returncode == 0 and common.endswith("/.git"):
        return common[: -len("/.git")]
    return cwd


def read_prompts(history: Path) -> dict[str, list[str]]:
    prompts: dict[str, list[str]] = collections.defaultdict(list)
    with open(history, errors="replace") as lines:
        for line in lines:
            record = parse_record(line)
            if record is not None and record.session_id:
                prompts[record.session_id].append(record.display)
    return prompts


def live_sessions(registry: Path) -> set[str]:
    records = (parse_record(path.read_bytes()) for path in registry.glob("*.json"))
    return {record.session_id for record in records if record is not None}


def resume_command(sid: str, root: str, unattended: str | None) -> str:
    command = f"cd {shlex.quote(root)} && claude --resume {sid}"
    if unattended:
        settings = json.dumps({"env": {"CCC_UNATTENDED": unattended}}, separators=(",", ":"))
        command += f" --settings {shlex.quote(settings)}"
    return command


def find_sessions(config: Path, boot_time: float, days: float) -> list[FoundSession]:
    prompts = read_prompts(config / "history.jsonl")
    live = live_sessions(config / "sessions")
    copies: dict[str, list[Path]] = collections.defaultdict(list)
    for path in (config / "projects").glob("*/*.jsonl"):
        copies[path.stem].append(path)

    found: list[tuple[float, FoundSession]] = []
    for sid, paths in copies.items():
        if sid in live or sid not in prompts:
            continue
        # The copy written last shows whether the session was running at shutdown. Resume from the
        # root can load an older copy than this one; resuming from the directory this copy was
        # written in would load it.
        path = max(paths, key=lambda copy: copy.stat().st_mtime)
        mtime = path.stat().st_mtime
        if not boot_time - days * 86400 <= mtime < boot_time:
            continue
        records = read_tail(path)
        if not records:
            continue
        clean_exit = records[-1].type in CLEAN_EXIT
        if clean_exit and boot_time - mtime > CLEAN_EXIT_BOOT_WINDOW_SECONDS:
            continue
        cwd = next((record.cwd for record in reversed(records) if record.cwd), None)
        # A later cd can leave the session anywhere; resume belongs to the project it was
        # started in.
        launched_in = launch_cwd(path)
        if cwd is None or launched_in is None:
            continue
        root = repo_root(launched_in)
        titles = (record.custom_title for record in reversed(records) if record.custom_title)
        unattended = unattended_marker(config, sid)
        session: FoundSession = {
            "session_id": sid,
            "title": next(titles, None),
            "root": root,
            "cwd": cwd,
            "last_activity": time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(mtime)),
            "idle_hours_before_boot": round((boot_time - mtime) / 3600, 1),
            "ambiguous_clean_exit": clean_exit,
            "prompts": len(prompts[sid]),
            "first_prompt": prompts[sid][0][:300],
            "last_prompt": prompts[sid][-1][:300],
            "unattended": unattended,
            "command": resume_command(sid, root, unattended),
        }
        found.append((mtime, session))
    found.sort(key=lambda item: item[0])
    return [session for _, session in found]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--days", type=float, default=14, help="how far before the boot to look (default: 14)"
    )
    parser.add_argument(
        "--config-dir",
        type=Path,
        default=config_dir(),
        help="Claude Code config directory",
    )
    args = parser.parse_args()
    found = find_sessions(args.config_dir, boot_time(), args.days)
    print(json.dumps(found, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
