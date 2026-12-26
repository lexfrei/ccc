#!/usr/bin/env python3
"""Runnable check for unattended_mark.py. Run: python3 test_unattended_mark.py"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Final
from unittest.mock import patch

import unattended_mark

HOOK: Final[Path] = Path(__file__).with_name("unattended_mark.py")
SESSION: Final[str] = "00000000-0000-4000-8000-000000000001"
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


def run(config: Path, marker: str | None, stdin: bytes | dict[str, object]) -> None:
    env = {key: value for key, value in os.environ.items() if key != "CCC_UNATTENDED"}
    env["CLAUDE_CONFIG_DIR"] = str(config)
    if marker is not None:
        env["CCC_UNATTENDED"] = marker
    result = subprocess.run(
        [sys.executable, str(HOOK)],
        input=stdin if isinstance(stdin, bytes) else json.dumps(stdin).encode(),
        env=env,
        cwd=config,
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
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(missing)}):
            unattended_mark.record(SESSION, "1")
            unattended_mark.record(SESSION, "")
        assert not missing.exists()


def test_an_unknown_home_does_not_fail_the_start() -> None:
    with (
        patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": ""}),
        patch.object(Path, "home", side_effect=RuntimeError),
    ):
        unattended_mark.record(SESSION, "1")


if __name__ == "__main__":
    for name, check in list(globals().items()):
        if name.startswith("test_"):
            check()
            print(f"ok {name}")
