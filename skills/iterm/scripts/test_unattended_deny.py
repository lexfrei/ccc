#!/usr/bin/env python3
"""Runnable check for unattended_deny.py. Run: python3 test_unattended_deny.py"""

import io
import json
import os
import subprocess
import sys
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from typing import Final
from unittest.mock import Mock, patch

import unattended_deny

HOOK: Final[Path] = Path(__file__).with_name("unattended_deny.py")
BASH: Final[dict[str, object]] = {
    "hook_event_name": "PermissionRequest",
    "tool_name": "Bash",
    "tool_input": {"command": 'rm -rf "$(cat list)"'},
}
UNREADABLE: Final[tuple[bytes, ...]] = (
    b"",
    b"not json",
    b'{"tool_name": "Bash"',
    b"[]",
    b"null",
    b"\xff\xfe",
    b"[" * 200_000,
)


def run(marker: str | None, stdin: bytes | dict[str, object]) -> str:
    env = {key: value for key, value in os.environ.items() if key != "CCC_UNATTENDED"}
    if marker is not None:
        env["CCC_UNATTENDED"] = marker
    result = subprocess.run(
        [sys.executable, str(HOOK)],
        input=stdin if isinstance(stdin, bytes) else json.dumps(stdin).encode(),
        env=env,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stderr == b"", result.stderr
    return result.stdout.decode()


def assert_denied(out: str) -> None:
    output: object = json.loads(out)
    assert isinstance(output, dict), output
    message = output["hookSpecificOutput"]["decision"]["message"]
    assert output == {
        "hookSpecificOutput": {
            "hookEventName": "PermissionRequest",
            "decision": {"behavior": "deny", "message": message},
        }
    }, output
    for part in ("No human", "refused automatically", "literal path", "manager"):
        assert part in message, part


def test_unmarked_session_is_left_alone() -> None:
    for marker in (None, "", "0", "true", "AGENTS"):
        assert run(marker, BASH) == "", marker
        assert run(marker, b"not json") == "", marker


def test_marked_session_denies_every_permission_prompt() -> None:
    assert_denied(run("1", BASH))
    assert_denied(run("1", {**BASH, "agent_id": "a1"}))
    for tool in ("Write", "WebFetch", "mcp__server__tool"):
        assert_denied(run("1", {"tool_name": tool, "tool_input": {}}))


def test_questions_and_plans_still_reach_the_human() -> None:
    for tool in ("AskUserQuestion", "ExitPlanMode"):
        request: dict[str, object] = {"tool_name": tool, "tool_input": {}}
        assert run("1", request) == "", tool
        assert run("agents", {**request, "agent_id": "a1"}) == "", tool


def test_marked_session_denies_when_input_is_unusable() -> None:
    for stdin in UNREADABLE:
        assert_denied(run("1", stdin))
    assert_denied(run("1", {}))
    assert_denied(run("1", {"tool_name": 7}))


def test_input_that_cannot_be_read_counts_as_unusable() -> None:
    failing = SimpleNamespace(buffer=SimpleNamespace(read=Mock(side_effect=OSError)))
    for stdin in (None, failing):
        for marker, denied in (("1", True), ("agents", False), ("", False)):
            out = io.StringIO()
            with (
                patch("sys.stdin", stdin),
                patch.dict(os.environ, {"CCC_UNATTENDED": marker}),
                redirect_stdout(out),
            ):
                unattended_deny.main()
            if denied:
                assert_denied(out.getvalue())
            else:
                assert out.getvalue() == "", marker


def test_agents_marker_spares_the_lead() -> None:
    assert_denied(run("agents", {**BASH, "agent_id": "a1", "agent_type": "Explore"}))
    assert run("agents", BASH) == ""
    # --agent sets agent_type on the lead's own calls too.
    assert run("agents", {**BASH, "agent_type": "reviewer"}) == ""


def test_agents_marker_keeps_the_prompt_when_the_caller_is_unknown() -> None:
    for stdin in UNREADABLE:
        assert run("agents", stdin) == "", stdin[:20]
    for agent_id in ("", 7, None):
        assert run("agents", {**BASH, "agent_id": agent_id}) == "", agent_id


if __name__ == "__main__":
    for name, check in list(globals().items()):
        if name.startswith("test_"):
            check()
            print(f"ok {name}")
