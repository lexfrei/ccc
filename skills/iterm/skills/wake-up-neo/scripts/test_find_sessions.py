"""Runnable with pytest or directly: python3 test_find_sessions.py"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import find_sessions as module
from find_sessions import (
    CLEAN_EXIT_BOOT_WINDOW_SECONDS,
    TAIL_BYTES,
    boot_time,
    config_dir,
    find_sessions,
)

BOOT: float = 1_000_000.0
# repo_root() cuts this at the worktree marker, so a test that uses it never runs git.
WORKTREE: str = "/repo/.claude/worktrees/wt"
MARK_HOOK: Path = Path(__file__).resolve().parents[3] / "scripts" / "unattended_mark.py"


def write_session(
    config: Path,
    sid: str,
    entries: list[dict[str, str]],
    mtime: float,
    prompts: int = 1,
    cwd: str = WORKTREE,
    text: str = "",
    folder: str = "-repo",
) -> None:
    project = config / "projects" / folder
    project.mkdir(parents=True, exist_ok=True)
    path = project / f"{sid}.jsonl"
    # A real transcript opens with entries that carry no cwd; the unparsable line must not end the
    # search for one.
    body = [
        {"type": "mode"},
        {"type": "agent-setting"},
        {"type": "user", "cwd": cwd, "timestamp": "2026-01-01T00:00:00Z", "text": text},
    ]
    path.write_text("not json\n" + "".join(json.dumps(e) + "\n" for e in body + entries))
    os.utime(path, (mtime, mtime))
    with open(config / "history.jsonl", "a") as history:
        for n in range(prompts):
            history.write(
                json.dumps({"sessionId": sid, "display": f"prompt {n}", "timestamp": 1}) + "\n"
            )


def make_config(tmp: str | Path) -> Path:
    config = Path(tmp)
    (config / "sessions").mkdir()
    (config / "history.jsonl").touch()
    return config


def test_only_killed_user_sessions_are_reported() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        config = make_config(tmp)
        turn_end = {"type": "system", "subtype": "turn_duration"}
        clean_exit = [turn_end, {"type": "last-prompt"}, {"type": "cost-state"}]
        title = {"type": "custom-title", "customTitle": "gpu track"}

        write_session(
            config, "killed", [title, turn_end], BOOT - 3600, cwd="/repo/.claude/worktrees/wt"
        )
        write_session(config, "exited", clean_exit, BOOT - 3600)
        write_session(
            config, "before-shutdown-window", clean_exit, BOOT - CLEAN_EXIT_BOOT_WINDOW_SECONDS - 1
        )
        write_session(
            config, "shutdown-window-edge", clean_exit, BOOT - CLEAN_EXIT_BOOT_WINDOW_SECONDS
        )
        write_session(config, "shutdown-exit", clean_exit, BOOT - 60)
        write_session(config, "crashed-near-boot", [turn_end], BOOT - 30)
        write_session(config, "teammate", [turn_end], BOOT - 3600, prompts=0)
        write_session(config, "ancient", [turn_end], BOOT - 90 * 86400)
        write_session(config, "after-boot", [turn_end], BOOT + 60)
        write_session(config, "resumed", [turn_end], BOOT - 3600)
        (config / "sessions" / "42.json").write_text(json.dumps({"sessionId": "resumed"}))

        found = find_sessions(config, boot_time=BOOT, days=14)

        assert [s["session_id"] for s in found] == [
            "killed",
            "shutdown-window-edge",
            "shutdown-exit",
            "crashed-near-boot",
        ]
        killed = found[0]
        assert killed["title"] == "gpu track"
        assert killed["root"] == "/repo"
        assert killed["command"] == "cd /repo && claude --resume killed"
        assert killed["idle_hours_before_boot"] == 1.0
        assert killed["last_prompt"] == "prompt 0"
        assert not killed["ambiguous_clean_exit"]
        assert all(s["ambiguous_clean_exit"] for s in found[1:-1])
        assert not found[-1]["ambiguous_clean_exit"]


def test_a_session_resumes_from_the_project_it_was_launched_in() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "config").mkdir()
        config = make_config(Path(tmp) / "config")
        checkout = Path(tmp) / "checkout"
        (checkout / "sub").mkdir(parents=True)
        (Path(tmp) / "outside").mkdir()
        # Neither the user's git configuration nor a repository around TMPDIR may be found.
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env |= {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CEILING_DIRECTORIES": str(Path(tmp).resolve()),
        }
        subprocess.run(["git", "init", "--quiet", str(checkout)], env=env, check=True)
        elsewhere = Path(tmp) / "config" / "projects" / "-checkout" / "memory"
        elsewhere.mkdir(parents=True)
        # The launch directory lies outside the tail the detector reads for everything else.
        filler = [{"type": "assistant", "text": "x" * 1000}] * (TAIL_BYTES // 1000 + 10)
        later = [
            {"type": "user", "cwd": str(elsewhere)},
            {"type": "system", "subtype": "turn_duration"},
        ]
        write_session(config, "manager", filler + later, BOOT - 3600, cwd="checkout/sub")
        write_session(config, "worker", later, BOOT - 1800, cwd="/repo/.claude/worktrees/wt")
        write_session(
            config,
            "long-first-prompt",
            later,
            BOOT - 900,
            cwd="checkout",
            text="x" * (TAIL_BYTES + 10),
        )
        write_session(config, "no-repository", later, BOOT - 600, cwd="outside")

        # TMPDIR may lie inside a worktree, where an absolute launch directory would be cut at the
        # worktree marker before git is asked. A relative one gets to git under any TMPDIR.
        previous = Path.cwd()
        os.chdir(tmp)
        try:
            with patch.dict(os.environ, env, clear=True):
                found = find_sessions(config, boot_time=BOOT, days=14)
        finally:
            os.chdir(previous)

        root = str(checkout.resolve())
        assert [(s["session_id"], s["root"]) for s in found] == [
            ("manager", root),
            ("worker", "/repo"),
            ("long-first-prompt", root),
            ("no-repository", "outside"),
        ]
        assert found[0]["command"] == f"cd {shlex.quote(root)} && claude --resume manager"
        assert found[0]["cwd"] == str(elsewhere)


def test_a_session_with_several_transcripts_is_judged_by_its_newest_copy() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        config = make_config(tmp)
        turn_end = {"type": "system", "subtype": "turn_duration"}
        clean_exit = [turn_end, {"type": "last-prompt"}, {"type": "cost-state"}]
        wt, wt_folder = "/repo/.claude/worktrees/wt", "-repo--claude-worktrees-wt"
        # Started in a worktree, then resumed from the root, which wrote a second copy in the root's
        # project folder.
        write_session(
            config, "resumed-from-root", [turn_end], BOOT - 7200, cwd=wt, folder=wt_folder
        )
        write_session(
            config,
            "resumed-from-root",
            [turn_end] * 2,
            BOOT - 600,
            prompts=0,
            cwd=wt,
            folder="-repo",
        )
        write_session(config, "exited-from-root", [turn_end], BOOT - 7200, cwd=wt, folder=wt_folder)
        write_session(
            config, "exited-from-root", clean_exit, BOOT - 3600, prompts=0, cwd=wt, folder="-repo"
        )
        write_session(
            config, "continued-in-worktree", [turn_end], BOOT - 1800, cwd=wt, folder=wt_folder
        )
        write_session(
            config,
            "continued-in-worktree",
            clean_exit,
            BOOT - 7200,
            prompts=0,
            cwd=wt,
            folder="-repo",
        )
        write_session(
            config, "restored-then-closed", [turn_end], BOOT - 3600, cwd=wt, folder=wt_folder
        )
        write_session(
            config,
            "restored-then-closed",
            clean_exit,
            BOOT + 600,
            prompts=0,
            cwd=wt,
            folder="-repo",
        )

        found = find_sessions(config, boot_time=BOOT, days=14)

        assert [(s["session_id"], s["idle_hours_before_boot"]) for s in found] == [
            ("continued-in-worktree", 0.5),
            ("resumed-from-root", 0.2),
        ]
        assert all(s["command"] == f"cd /repo && claude --resume {s['session_id']}" for s in found)


def test_a_recorded_marker_returns_with_the_session() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        config = make_config(tmp)
        state = config / "iterm-unattended"
        state.mkdir()
        recorded: dict[str, bytes | None] = {
            "worker": b"1",
            "lead": b"agents",
            "attended": None,
            "empty": b"",
            "other-value": b"0",
            "trailing-newline": b"1\n",
            "shell": b"1' ; touch /tmp/x ; '",
            "not-text": b"\xff\xfe",
        }
        for age, (sid, marker) in enumerate(recorded.items()):
            write_session(config, sid, [{"type": "system"}], BOOT - 3600 + age)
            if marker is not None:
                (state / sid).write_bytes(marker)
        write_session(config, "unreadable", [{"type": "system"}], BOOT - 60)
        (state / "unreadable").mkdir()

        found = {s["session_id"]: s for s in find_sessions(config, BOOT, 14)}

        assert set(found) == {*recorded, "unreadable"}
        for sid, value in (("worker", "1"), ("lead", "agents")):
            assert found[sid]["unattended"] == value
            assert found[sid]["command"] == (
                f"cd /repo && claude --resume {sid} "
                f"""--settings '{{"env":{{"CCC_UNATTENDED":"{value}"}}}}'"""
            )
        for sid in set(found) - {"worker", "lead"}:
            assert found[sid]["unattended"] is None, sid
            assert found[sid]["command"] == f"cd /repo && claude --resume {sid}"


def test_a_marker_does_not_change_which_copy_or_directory_is_used() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        config = make_config(tmp)
        wt, wt_folder = "/repo/.claude/worktrees/wt", "-repo--claude-worktrees-wt"
        entries = [{"type": "system"}]
        write_session(config, "w", entries, BOOT - 7200, cwd=wt, folder=wt_folder)
        write_session(config, "w", entries, BOOT - 600, prompts=0, cwd=wt)

        (before,) = find_sessions(config, BOOT, 14)
        (config / "iterm-unattended").mkdir()
        (config / "iterm-unattended" / "w").write_text("1")
        (after,) = find_sessions(config, BOOT, 14)

        assert after["command"].startswith(before["command"] + " --settings ")
        assert {**after, "unattended": None, "command": before["command"]} == before


def test_the_hook_writes_where_the_search_reads() -> None:
    for variable in (None, "", "custom"):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            env = {key: value for key, value in os.environ.items() if key != "CLAUDE_CONFIG_DIR"}
            env |= {"HOME": tmp, "CCC_UNATTENDED": "1"}
            if variable is not None:
                env["CLAUDE_CONFIG_DIR"] = variable and str(home / variable)
            (home / (variable or ".claude")).mkdir()
            config = make_config(home / (variable or ".claude"))
            write_session(config, "worker", [{"type": "system"}], BOOT - 60)
            subprocess.run(
                [sys.executable, str(MARK_HOOK)],
                input=json.dumps({"session_id": "worker"}).encode(),
                env=env,
                cwd=tmp,
                check=True,
            )

            with patch.dict(os.environ, env, clear=True):
                assert config_dir() == config, variable
                assert [s["unattended"] for s in find_sessions(config_dir(), BOOT, 14)] == ["1"], (
                    variable
                )


def test_records_that_are_not_what_was_expected_are_skipped() -> None:
    broken = ["not json", "[]", "null", "7", "[" * 200_000]
    with tempfile.TemporaryDirectory() as tmp:
        config = make_config(tmp)
        history = config / "history.jsonl"
        no_session = [json.dumps(value) for value in ({}, {"sessionId": 7}, {"sessionId": ""})]
        no_text = [json.dumps({"sessionId": "worker", "display": value}) for value in (None, 7)]
        history.write_text("\n".join([*broken, *no_session, *no_text]) + "\n")
        write_session(config, "worker", [{"type": "system"}], BOOT - 60)
        transcript = config / "projects" / "-repo" / "worker.jsonl"
        wrong_types = json.dumps({"type": ["last-prompt"], "cwd": 7, "customTitle": {}})
        transcript.write_text("\n".join([*broken, transcript.read_text(), wrong_types, *broken]))
        os.utime(transcript, (BOOT - 60, BOOT - 60))
        for number, text in enumerate([*broken, "{}", '{"sessionId": 7}']):
            (config / "sessions" / f"{number}.json").write_text(text)
        (config / "sessions" / "binary.json").write_bytes(b"\xff\xfe")

        (found,) = find_sessions(config, BOOT, 14)

        assert (found["session_id"], found["title"], found["cwd"]) == ("worker", None, WORKTREE)
        assert not found["ambiguous_clean_exit"]
        assert (found["prompts"], found["first_prompt"], found["last_prompt"]) == (
            3,
            "",
            "prompt 0",
        )


def test_a_transcript_that_names_no_directory_is_left_out() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        config = make_config(tmp)
        for sid, text in (
            ("empty", ""),
            ("unparsable", "not json"),
            ("no-cwd", '{"type": "mode"}'),
        ):
            write_session(config, sid, [], BOOT - 60)
            transcript = config / "projects" / "-repo" / f"{sid}.jsonl"
            transcript.write_text(text)
            os.utime(transcript, (BOOT - 60, BOOT - 60))

        assert find_sessions(config, BOOT, 14) == []


def test_the_boot_time_is_read_from_the_kernel() -> None:
    def sysctl(stdout: str) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], 0, stdout=stdout)

    with patch("subprocess.run", return_value=sysctl("{ sec = 1000000, usec = 5 } Mon Jan 12")):
        assert boot_time() == BOOT
    with patch("subprocess.run", return_value=sysctl("unknown")):
        try:
            boot_time()
        except RuntimeError as error:
            assert "unknown" in str(error)
        else:
            raise AssertionError("an unreadable boot time was accepted")


def test_the_command_line_prints_the_sessions_as_json() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        config = make_config(tmp)
        title = {"type": "custom-title", "customTitle": "жük"}
        write_session(config, "recent", [title], BOOT - 3600, prompts=2)
        write_session(config, "older", [title], BOOT - 3 * 86400)

        def run(*args: str) -> str:
            out = io.StringIO()
            with (
                patch("sys.argv", ["find_sessions.py", *args]),
                patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": tmp}),
                patch.object(module, "boot_time", return_value=BOOT),
                contextlib.redirect_stdout(out),
            ):
                module.main()
            return out.getvalue()

        printed = run("--days", "1")
        (session,) = json.loads(printed)
        assert printed == json.dumps([session], ensure_ascii=False, indent=2) + "\n"
        assert session.pop("last_activity")
        assert list(session.items()) == [
            ("session_id", "recent"),
            ("title", "жük"),
            ("root", "/repo"),
            ("cwd", WORKTREE),
            ("idle_hours_before_boot", 1.0),
            ("ambiguous_clean_exit", False),
            ("prompts", 2),
            ("first_prompt", "prompt 0"),
            ("last_prompt", "prompt 1"),
            ("unattended", None),
            ("command", "cd /repo && claude --resume recent"),
        ]
        assert [s["session_id"] for s in json.loads(run())] == ["older", "recent"]
        with tempfile.TemporaryDirectory() as empty:
            make_config(empty)
            assert run("--config-dir", empty) == "[]\n"


if __name__ == "__main__":
    for name, check in list(globals().items()):
        if name.startswith("test_"):
            check()
            print(f"ok {name}")
