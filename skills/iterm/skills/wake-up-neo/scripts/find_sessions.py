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
from pathlib import Path

# A normal exit appends these as the transcript's final entries. Shutdown can
# append them too, so they are ambiguous when written shortly before boot.
CLEAN_EXIT = {"last-prompt", "cost-state"}
CLEAN_EXIT_BOOT_WINDOW_SECONDS = 5 * 60
TAIL_BYTES = 1_000_000
WORKTREE_MARK = "/.claude/worktrees/"
UNATTENDED_VALUES: frozenset[str] = frozenset({"1", "agents"})


def config_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def unattended_marker(config: Path, sid: str) -> str | None:
    """The CCC_UNATTENDED value the plugin's SessionStart hook recorded at the last start."""
    try:
        marker = (config / "iterm-unattended" / sid).read_text()
    except (OSError, ValueError):
        return None
    return marker if marker in UNATTENDED_VALUES else None


def boot_time():
    out = subprocess.run(["sysctl", "-n", "kern.boottime"], capture_output=True, text=True, check=True).stdout
    return float(re.search(r"sec = (\d+)", out).group(1))


def read_tail(path):
    with open(path, "rb") as handle:
        size = handle.seek(0, os.SEEK_END)
        handle.seek(max(0, size - TAIL_BYTES))
        lines = handle.read().split(b"\n")
    entries = []
    for line in lines[1:] if size > TAIL_BYTES else lines:
        try:
            entries.append(json.loads(line))
        except ValueError:
            continue
    return entries


def launch_cwd(path: Path) -> str | None:
    """The directory the session was started in: the first working directory its transcript records."""
    # line by line with no byte cap: a first prompt can be longer than any cap, and a cut line has no cwd
    with open(path, "rb") as handle:
        for line in handle:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if entry.get("cwd"):
                return entry["cwd"]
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


def find_sessions(config, boot_time, days):
    config = Path(config)
    prompts = collections.defaultdict(list)
    with open(config / "history.jsonl", errors="replace") as history:
        for line in history:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if entry.get("sessionId"):
                prompts[entry["sessionId"]].append(entry.get("display", ""))

    live = set()
    for registry in (config / "sessions").glob("*.json"):
        try:
            live.add(json.loads(registry.read_text()).get("sessionId"))
        except ValueError:
            continue

    copies = collections.defaultdict(list)
    for path in (config / "projects").glob("*/*.jsonl"):
        copies[path.stem].append(path)

    found = []
    for sid, paths in copies.items():
        if sid in live or not prompts[sid]:
            continue
        # the copy written last shows whether the session was running at shutdown
        # resume from the root can load an older copy than this one; resuming from the directory this copy was written in would load it
        path = max(paths, key=lambda copy: copy.stat().st_mtime)
        mtime = path.stat().st_mtime
        if not boot_time - days * 86400 <= mtime < boot_time:
            continue
        entries = read_tail(path)
        if not entries:
            continue
        ambiguous_clean_exit = entries[-1].get("type") in CLEAN_EXIT and boot_time - mtime <= CLEAN_EXIT_BOOT_WINDOW_SECONDS
        if entries[-1].get("type") in CLEAN_EXIT and not ambiguous_clean_exit:
            continue
        cwd = next((e["cwd"] for e in reversed(entries) if e.get("cwd")), None)
        if not cwd:
            continue
        # a later cd can leave the session anywhere; resume belongs to the project it was started in
        root = repo_root(launch_cwd(path))
        command = f"cd {shlex.quote(root)} && claude --resume {sid}"
        unattended = unattended_marker(config, sid)
        if unattended:
            settings = json.dumps({"env": {"CCC_UNATTENDED": unattended}}, separators=(",", ":"))
            command += f" --settings {shlex.quote(settings)}"
        found.append(
            {
                "session_id": sid,
                "title": next((e["customTitle"] for e in reversed(entries) if e.get("customTitle")), None),
                "root": root,
                "cwd": cwd,
                "last_activity": time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(mtime)),
                "idle_hours_before_boot": round((boot_time - mtime) / 3600, 1),
                "ambiguous_clean_exit": ambiguous_clean_exit,
                "prompts": len(prompts[sid]),
                "first_prompt": prompts[sid][0][:300],
                "last_prompt": prompts[sid][-1][:300],
                "unattended": unattended,
                "command": command,
                "_mtime": mtime,
            }
        )
    found.sort(key=lambda s: s.pop("_mtime"))
    return found


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--days", type=float, default=14, help="how far before the boot to look (default: 14)")
    parser.add_argument(
        "--config-dir",
        default=config_dir(),
        help="Claude Code config directory",
    )
    args = parser.parse_args()
    print(json.dumps(find_sessions(args.config_dir, boot_time(), args.days), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
