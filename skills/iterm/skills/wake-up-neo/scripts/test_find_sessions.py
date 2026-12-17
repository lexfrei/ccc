"""Runnable with pytest or directly: python3 test_find_sessions.py"""

import json
import os
import subprocess
import tempfile
from pathlib import Path

from find_sessions import CLEAN_EXIT_BOOT_WINDOW_SECONDS, TAIL_BYTES, find_sessions

BOOT = 1_000_000.0


def write_session(config, sid, entries, mtime, prompts=1, cwd="/repo", text="", folder="-repo"):
    project = config / "projects" / folder
    project.mkdir(parents=True, exist_ok=True)
    path = project / f"{sid}.jsonl"
    # a real transcript opens with entries that carry no cwd; the unparsable line must not end the search for one
    body = [{"type": "mode"}, {"type": "agent-setting"}, {"type": "user", "cwd": cwd, "timestamp": "2026-01-01T00:00:00Z", "text": text}]
    path.write_text("not json\n" + "".join(json.dumps(e) + "\n" for e in body + entries))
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


def test_a_session_resumes_from_the_project_it_was_launched_in():
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "config").mkdir()
        config = make_config(Path(tmp) / "config")
        checkout = Path(tmp) / "checkout"
        (checkout / "sub").mkdir(parents=True)
        subprocess.run(["git", "init", "--quiet", str(checkout)], check=True)
        elsewhere = Path(tmp) / "config" / "projects" / "-checkout" / "memory"
        elsewhere.mkdir(parents=True)
        # the launch directory lies outside the tail the detector reads for everything else
        filler = [{"type": "assistant", "text": "x" * 1000}] * (TAIL_BYTES // 1000 + 10)
        later = [{"type": "user", "cwd": str(elsewhere)}, {"type": "system", "subtype": "turn_duration"}]
        write_session(config, "manager", filler + later, BOOT - 3600, cwd=str(checkout / "sub"))
        write_session(config, "worker", later, BOOT - 1800, cwd="/repo/.claude/worktrees/wt")
        write_session(config, "long-first-prompt", later, BOOT - 900, cwd=str(checkout), text="x" * (TAIL_BYTES + 10))

        found = find_sessions(config, boot_time=BOOT, days=14)

        root = str(checkout.resolve())
        assert [(s["session_id"], s["root"]) for s in found] == [
            ("manager", root), ("worker", "/repo"), ("long-first-prompt", root)]
        assert found[0]["command"] == f"cd {root} && claude --resume manager"
        assert found[0]["cwd"] == str(elsewhere)


def test_a_session_with_several_transcripts_is_judged_by_its_newest_copy():
    with tempfile.TemporaryDirectory() as tmp:
        config = make_config(tmp)
        turn_end = {"type": "system", "subtype": "turn_duration"}
        clean_exit = [turn_end, {"type": "last-prompt"}, {"type": "cost-state"}]
        wt, wt_folder = "/repo/.claude/worktrees/wt", "-repo--claude-worktrees-wt"
        # started in a worktree, then resumed from the root, which wrote a second copy in the root's project folder
        write_session(config, "resumed-from-root", [turn_end], BOOT - 7200, cwd=wt, folder=wt_folder)
        write_session(config, "resumed-from-root", [turn_end] * 2, BOOT - 600, prompts=0, cwd=wt, folder="-repo")
        write_session(config, "exited-from-root", [turn_end], BOOT - 7200, cwd=wt, folder=wt_folder)
        write_session(config, "exited-from-root", clean_exit, BOOT - 3600, prompts=0, cwd=wt, folder="-repo")
        write_session(config, "continued-in-worktree", [turn_end], BOOT - 1800, cwd=wt, folder=wt_folder)
        write_session(config, "continued-in-worktree", clean_exit, BOOT - 7200, prompts=0, cwd=wt, folder="-repo")
        write_session(config, "restored-then-closed", [turn_end], BOOT - 3600, cwd=wt, folder=wt_folder)
        write_session(config, "restored-then-closed", clean_exit, BOOT + 600, prompts=0, cwd=wt, folder="-repo")

        found = find_sessions(config, boot_time=BOOT, days=14)

        assert [(s["session_id"], s["idle_hours_before_boot"]) for s in found] == [
            ("continued-in-worktree", 0.5), ("resumed-from-root", 0.2)]
        assert all(s["command"] == f"cd /repo && claude --resume {s['session_id']}" for s in found)


if __name__ == "__main__":
    test_only_killed_user_sessions_are_reported()
    test_a_session_resumes_from_the_project_it_was_launched_in()
    test_a_session_with_several_transcripts_is_judged_by_its_newest_copy()
    print("ok")
