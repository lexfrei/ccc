"""Runnable with pytest or directly: python3 test_find_sessions.py"""

import json
import os
import tempfile
from pathlib import Path

from find_sessions import CLEAN_EXIT_BOOT_WINDOW_SECONDS, find_sessions

BOOT = 1_000_000.0


def write_session(config, sid, entries, mtime, prompts=1, cwd="/repo"):
    project = config / "projects" / "-repo"
    project.mkdir(parents=True, exist_ok=True)
    path = project / f"{sid}.jsonl"
    body = [{"type": "user", "cwd": cwd, "timestamp": "2026-01-01T00:00:00Z"}] + entries
    path.write_text("".join(json.dumps(e) + "\n" for e in body))
    os.utime(path, (mtime, mtime))
    with open(config / "history.jsonl", "a") as history:
        for n in range(prompts):
            history.write(json.dumps({"sessionId": sid, "display": f"prompt {n}", "timestamp": 1}) + "\n")


def make_config(tmp):
    config = Path(tmp)
    (config / "sessions").mkdir()
    (config / "history.jsonl").touch()
    return config


def test_only_killed_user_sessions_are_reported():
    with tempfile.TemporaryDirectory() as tmp:
        config = make_config(tmp)
        turn_end = {"type": "system", "subtype": "turn_duration"}
        clean_exit = [turn_end, {"type": "last-prompt"}, {"type": "cost-state"}]
        title = {"type": "custom-title", "customTitle": "gpu track"}

        write_session(config, "killed", [title, turn_end], BOOT - 3600, cwd="/repo/.claude/worktrees/wt")
        write_session(config, "exited", clean_exit, BOOT - 3600)
        write_session(config, "before-shutdown-window", clean_exit, BOOT - CLEAN_EXIT_BOOT_WINDOW_SECONDS - 1)
        write_session(config, "shutdown-window-edge", clean_exit, BOOT - CLEAN_EXIT_BOOT_WINDOW_SECONDS)
        write_session(config, "shutdown-exit", clean_exit, BOOT - 60)
        write_session(config, "crashed-near-boot", [turn_end], BOOT - 30)
        write_session(config, "teammate", [turn_end], BOOT - 3600, prompts=0)
        write_session(config, "ancient", [turn_end], BOOT - 90 * 86400)
        write_session(config, "after-boot", [turn_end], BOOT + 60)
        write_session(config, "resumed", [turn_end], BOOT - 3600)
        (config / "sessions" / "42.json").write_text(json.dumps({"sessionId": "resumed"}))

        found = find_sessions(config, boot_time=BOOT, days=14)

        assert [s["session_id"] for s in found] == ["killed", "shutdown-window-edge", "shutdown-exit", "crashed-near-boot"]
        killed = found[0]
        assert killed["title"] == "gpu track"
        assert killed["root"] == "/repo"
        assert killed["command"] == "cd /repo && claude --resume killed"
        assert killed["idle_hours_before_boot"] == 1.0
        assert killed["last_prompt"] == "prompt 0"
        assert not killed["ambiguous_clean_exit"]
        assert all(s["ambiguous_clean_exit"] for s in found[1:-1])
        assert not found[-1]["ambiguous_clean_exit"]


if __name__ == "__main__":
    test_only_killed_user_sessions_are_reported()
    print("ok")
