#!/usr/bin/env python3
"""Runnable check for unattended_mark.py. Run: python3 test_unattended_mark.py"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Final
from unittest.mock import Mock, patch

import unattended_mark

HOOK: Final[Path] = Path(__file__).with_name("unattended_mark.py")
SESSION: Final[str] = "00000000-0000-4000-8000-000000000001"
NOW: Final[float] = 2_000_000_000.0
SOURCES: Final[tuple[str, ...]] = ("startup", "resume", "clear", "compact", "fork")
UNREADABLE: Final[tuple[bytes, ...]] = (
    b"",
    b"not json",
    b'{"session_id": "abc"',
    b"[]",
    b"null",
    b"\xff\xfe",
    b"[" * 200_000,
)


def run(
    config: Path,
    marker: str | None,
    stdin: bytes | dict[str, object],
    cwd: Path | None = None,
) -> None:
    env = {key: value for key, value in os.environ.items() if key != "CCC_UNATTENDED"}
    env["CLAUDE_CONFIG_DIR"] = str(config)
    if marker is not None:
        env["CCC_UNATTENDED"] = marker
    result = subprocess.run(
        [sys.executable, str(HOOK)],
        input=stdin if isinstance(stdin, bytes) else json.dumps(stdin).encode(),
        env=env,
        cwd=cwd or config,
        capture_output=True,
        check=False,
    )
    assert (result.returncode, result.stdout, result.stderr) == (0, b"", b""), result


def start(session_id: object = SESSION, source: str = "startup") -> dict[str, object]:
    return {"hook_event_name": "SessionStart", "session_id": session_id, "source": source}


def files(config: Path) -> dict[str, str]:
    return {
        str(path.relative_to(config)): path.read_text()
        for path in config.rglob("*")
        if path.is_file()
    }


def test_each_allowed_value_is_recorded_from_every_source() -> None:
    for marker in ("1", "agents"):
        for source in SOURCES:
            with tempfile.TemporaryDirectory() as tmp:
                run(Path(tmp), marker, start(source=source))
                assert files(Path(tmp)) == {f"iterm-unattended/{SESSION}": marker}, source


def test_the_last_start_replaces_the_recorded_value() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        run(Path(tmp), "agents", start())
        run(Path(tmp), "1", start(source="resume"))
        assert files(Path(tmp)) == {f"iterm-unattended/{SESSION}": "1"}


def test_an_unmarked_start_records_nothing() -> None:
    for marker in (None, "", "0", "true", "AGENTS", "1\n"):
        with tempfile.TemporaryDirectory() as tmp:
            run(Path(tmp), marker, start())
            assert list(Path(tmp).iterdir()) == [], marker


def test_an_unmarked_start_removes_only_its_own_file() -> None:
    other = SESSION[:-1] + "2"
    for marker in (None, "", "0", "true"):
        with tempfile.TemporaryDirectory() as tmp:
            run(Path(tmp), "1", start())
            run(Path(tmp), "1", start(other))
            run(Path(tmp), marker, start(source="resume"))
            assert files(Path(tmp)) == {f"iterm-unattended/{other}": "1"}, marker


def test_unreadable_input_changes_nothing() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        run(Path(tmp), "1", start())
        for marker in (None, "agents"):
            run(Path(tmp), marker, {})
            for stdin in UNREADABLE:
                run(Path(tmp), marker, stdin)
        assert files(Path(tmp)) == {f"iterm-unattended/{SESSION}": "1"}


def test_input_that_cannot_be_read_changes_nothing() -> None:
    failing = SimpleNamespace(buffer=SimpleNamespace(read=Mock(side_effect=OSError)))
    with tempfile.TemporaryDirectory() as tmp:
        run(Path(tmp), "1", start())
        for stdin in (None, failing):
            for marker in ("", "agents"):
                env = {"CLAUDE_CONFIG_DIR": tmp, "CCC_UNATTENDED": marker}
                with patch("sys.stdin", stdin), patch.dict(os.environ, env):
                    unattended_mark.main()
        assert files(Path(tmp)) == {f"iterm-unattended/{SESSION}": "1"}


def test_an_id_that_is_not_a_plain_id_is_never_a_file_name() -> None:
    ids = ("", ".", "..", "../escape", "/etc/x", "a/b", "a.b", "-a", "a\n", "a\0", "é", "a" * 65)
    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp) / "config"
        (config / "iterm-unattended").mkdir(parents=True)
        (config / "escape").write_text("untouched")
        for session_id in (*ids, 7, None, [SESSION]):
            for marker in (None, "1"):
                run(config, marker, start(session_id))
        assert files(Path(tmp)) == {"config/escape": "untouched"}


def test_an_unusable_directory_does_not_fail_the_start() -> None:
    for marker in (None, "1"):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp)
            (config / "iterm-unattended").write_text("a file, not a directory")
            run(config, marker, start())
            assert files(config) == {"iterm-unattended": "a file, not a directory"}

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "iterm-unattended"
            state.mkdir()
            (state / SESSION).write_text("agents")
            (state / SESSION).chmod(0o400)
            state.chmod(0o500)
            try:
                run(Path(tmp), marker, start())
                assert files(Path(tmp)) == {f"iterm-unattended/{SESSION}": "agents"}
            finally:
                state.chmod(0o700)


def test_a_missing_config_directory_is_not_created() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        missing = Path(tmp) / "missing"
        for marker in ("1", ""):
            run(missing, marker, start(), cwd=Path(tmp))
        assert not missing.exists()


def test_an_unknown_home_does_not_fail_the_start() -> None:
    with (
        patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": ""}),
        patch.object(Path, "home", side_effect=RuntimeError),
        patch("sys.stdin", SimpleNamespace(buffer=io.BytesIO(json.dumps(start()).encode()))),
    ):
        unattended_mark.main()


def make_state(config: Path, ages: dict[str, float]) -> Path:
    """A config with one project, and state files last written `ages` seconds before NOW."""
    (config / "projects" / "-repo").mkdir(parents=True)
    state = config / "iterm-unattended"
    state.mkdir()
    for name, age in ages.items():
        (state / name).write_text("1")
        os.utime(state / name, (NOW - age, NOW - age))
    return state


def left(state: Path) -> set[str]:
    return {path.name for path in state.iterdir()}


def test_only_an_old_file_without_a_transcript_is_pruned() -> None:
    limit = unattended_mark.PRUNE_AFTER_SECONDS
    assert limit == 30 * 24 * 60 * 60
    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp)
        ages = dict.fromkeys(("gone", "listed", "not.an.id", SESSION), limit + 1.0)
        state = make_state(config, {**ages, "at-the-limit": limit, "fresh": 0, "future": -limit})
        (config / "projects" / "-repo" / "listed.jsonl").touch()
        (config / "projects" / "-repo" / "gone.txt").touch()
        (config / "projects" / "gone.jsonl").touch()

        unattended_mark.prune(config, SESSION, NOW)

        assert left(state) == {"listed", "not.an.id", SESSION, "at-the-limit", "fresh", "future"}


def test_only_regular_files_of_the_state_directory_are_pruned() -> None:
    old = unattended_mark.PRUNE_AFTER_SECONDS + 1.0
    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp) / "config"
        state = make_state(config, {"gone": old})
        outside = Path(tmp) / "outside"
        outside.mkdir()
        (outside / "document").write_text("untouched")
        (state / "link").symlink_to(outside / "document")
        (state / "dangling").symlink_to(outside / "missing")
        (state / "directory").mkdir()
        for path in (outside / "document", state / "link", state / "dangling", state / "directory"):
            os.utime(path, (NOW - old, NOW - old), follow_symlinks=False)

        unattended_mark.prune(config, SESSION, NOW)

        assert left(state) == {"link", "dangling", "directory"}
        assert left(outside) == {"document"}


def test_a_state_directory_that_is_a_symlink_is_not_pruned() -> None:
    old = unattended_mark.PRUNE_AFTER_SECONDS + 1.0
    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp) / "config"
        state = make_state(config, {"LICENSE": old})
        outside = state.rename(Path(tmp) / "outside")
        state.symlink_to(outside)

        unattended_mark.prune(config, SESSION, NOW)

        assert left(outside) == {"LICENSE"}


def test_nothing_is_pruned_when_the_transcripts_cannot_be_listed() -> None:
    old = unattended_mark.PRUNE_AFTER_SECONDS + 1.0
    for unreadable in ("projects", "projects/-repo"):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp)
            state = make_state(config, {"unknown": old})
            (config / unreadable).chmod(0)
            try:
                unattended_mark.prune(config, SESSION, NOW)
            finally:
                (config / unreadable).chmod(0o700)
            assert left(state) == {"unknown"}, unreadable

    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp)
        state = make_state(config, {"unknown": old})
        (config / "projects" / "-repo").rmdir()
        (config / "projects").rmdir()
        unattended_mark.prune(config, SESSION, NOW)
        assert left(state) == {"unknown"}


def test_a_state_directory_that_cannot_be_used_is_left_alone() -> None:
    old = unattended_mark.PRUNE_AFTER_SECONDS + 1.0
    for mode in (0, 0o400, 0o500):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp)
            state = make_state(config, {"gone": old})
            state.chmod(mode)
            try:
                unattended_mark.prune(config, SESSION, NOW)
            finally:
                state.chmod(0o700)
            assert left(state) == {"gone"}, oct(mode)


def test_an_empty_or_missing_state_directory_is_fine() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp)
        state = make_state(config, {})
        unattended_mark.prune(config, SESSION, NOW)
        assert left(state) == set()
        state.rmdir()
        unattended_mark.prune(config, SESSION, NOW)
        assert not state.exists()


def test_transcripts_are_not_searched_for_fresh_files() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp)
        make_state(config, {"fresh": 0, "another": 60})
        with patch.object(unattended_mark, "transcript_ids") as search:
            unattended_mark.prune(config, SESSION, NOW)
        search.assert_not_called()


def test_every_recognized_start_prunes() -> None:
    old = time.time() - 2 * unattended_mark.PRUNE_AFTER_SECONDS
    for marker in ("1", None):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp)
            state = make_state(config, {"gone": 0, "fresh": 0})
            os.utime(state / "gone", (old, old))
            os.utime(state / "fresh")
            run(config, marker, {})
            assert left(state) == {"gone", "fresh"}
            run(config, marker, start())
            assert left(state) == {"fresh"} | ({SESSION} if marker else set())


if __name__ == "__main__":
    for name, check in list(globals().items()):
        if name.startswith("test_"):
            check()
            print(f"ok {name}")
