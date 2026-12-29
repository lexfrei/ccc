"""Runnable with pytest or directly: python3 test_rise.py"""

import asyncio
import io
import json
import os
import sys
import tempfile
import unittest
from collections.abc import Callable, Coroutine
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import rise

SID: str = "89b088b9-6baf-4465-a7e9-63efc6f511be"
CALLER: str = "w4t0p0:PANE-1"
TTY: str = "/dev/ttys042"
COMMAND: str = "cd /repo && claude --resume x"


class FakeSession:
    def __init__(self, session_id: str, log: list[str]) -> None:
        self.session_id = session_id
        self.log = log
        self.tty = TTY

    async def async_get_variable(self, name: str) -> str:
        return {"tty": self.tty}[name]

    async def async_send_text(self, text: str, suppress_broadcast: bool = False) -> None:
        self.log.append(f"typed {text!r} broadcast={not suppress_broadcast}")


class FakeTab:
    def __init__(self, log: list[str], *session_ids: str) -> None:
        self.log = log
        self.all_sessions = [FakeSession(session_id, log) for session_id in session_ids]
        self.current_session: FakeSession | None = self.all_sessions[0]

    async def async_close(self, force: bool = False) -> None:
        self.log.append(f"closed {self.all_sessions[0].session_id} force={force}")


class FakeWindow:
    def __init__(self, log: list[str], *tabs: FakeTab, creates: str = "tab") -> None:
        self.log = log
        self.tabs = list(tabs)
        self.creates = creates

    async def async_create_tab(self, index: int | None = None) -> FakeTab | None:
        self.log.append(f"created at {index}")
        if self.creates == "error":
            raise RuntimeError("no such profile")
        new = FakeTab(self.log, "NEW")
        if self.creates == "empty tab":
            new.current_session = None
        return new if self.creates != "nothing" else None


def run_rise(app: SimpleNamespace, tty: str = TTY) -> str:
    """Run rise() and return what it wrote to stderr on exit, or an empty string."""
    try:
        asyncio.run(rise.rise(app, rise.Plan(CALLER, tty, COMMAND)))  # type: ignore[arg-type]
    except SystemExit as stop:
        return str(stop.code)
    return ""


class RiseTest(unittest.TestCase):
    def setUp(self) -> None:
        self.log: list[str] = []

    def test_opens_to_the_right_types_then_closes_the_old_tab(self) -> None:
        other = FakeWindow(self.log, FakeTab(self.log, "ELSEWHERE"))
        window = FakeWindow(
            self.log,
            FakeTab(self.log, "LEFT"),
            FakeTab(self.log, "SPLIT", "PANE-1"),
            FakeTab(self.log, "RIGHT"),
        )
        self.assertEqual(run_rise(SimpleNamespace(terminal_windows=[other, window])), "")
        self.assertEqual(
            self.log,
            [
                "created at 2",
                f"typed {COMMAND + chr(10)!r} broadcast=False",
                "closed SPLIT force=True",
            ],
        )

    def test_unknown_pane_touches_nothing(self) -> None:
        window = FakeWindow(self.log, FakeTab(self.log, "LEFT"))
        self.assertIn("nothing was opened", run_rise(SimpleNamespace(terminal_windows=[window])))
        self.assertEqual(self.log, [])

    def test_pane_on_another_terminal_touches_nothing(self) -> None:
        window = FakeWindow(self.log, FakeTab(self.log, "PANE-1"))
        failure = run_rise(SimpleNamespace(terminal_windows=[window]), tty="/dev/ttys099")
        self.assertIn("not the terminal of this session", failure)
        self.assertEqual(self.log, [])

    def test_old_tab_survives_when_no_tab_was_created(self) -> None:
        for creates, reason in (("nothing", ""), ("empty tab", ""), ("error", "no such profile")):
            with self.subTest(creates=creates):
                self.log.clear()
                window = FakeWindow(self.log, FakeTab(self.log, "PANE-1"), creates=creates)
                failure = run_rise(SimpleNamespace(terminal_windows=[window]))
                self.assertIn("stays open", failure)
                self.assertIn(reason, failure)
                self.assertEqual(self.log, ["created at 1"])


class BuildCommandTest(unittest.TestCase):
    def test_waits_for_the_delay_and_then_for_the_old_process(self) -> None:
        self.assertEqual(
            rise.build_command("/src/my app", SID, 7, 800),
            "cd '/src/my app' && sleep 7 && while kill -0 800 2>/dev/null; do sleep 1; done"
            f" && claude --resume {SID}",
        )

    def test_marker_and_config_directory_are_passed_back(self) -> None:
        self.assertTrue(
            rise.build_command("/src", SID, 5, 800, "agents", "/my conf").endswith(
                f""" && CLAUDE_CONFIG_DIR='/my conf' claude --resume {SID}"""
                """ --settings '{"env":{"CCC_UNATTENDED":"agents"}}'"""
            )
        )

    def test_rejects_control_characters(self) -> None:
        for root, config in (("/src/a\nrm", ""), ("/src/a\x7f", ""), ("/src", "/conf\x1b")):
            with self.subTest(root=root, config=config), self.assertRaises(ValueError):
                rise.build_command(root, SID, 5, 800, None, config)

    def test_typed_line_stays_under_1024_bytes(self) -> None:
        fixed = len(rise.build_command("/", SID, 5, 800))
        self.assertEqual(len(rise.build_command("/" + "a" * (1023 - fixed), SID, 5, 800)), 1023)
        with self.assertRaises(ValueError):
            rise.build_command("/" + "a" * (1024 - fixed), SID, 5, 800)


class PlanTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name).resolve()
        self.config = self.home / "conf"
        self.env = {
            "CLAUDE_CONFIG_DIR": str(self.config),
            "CLAUDE_CODE_SESSION_ID": SID,
            "CLAUDE_PID": "800",
            "ITERM_SESSION_ID": CALLER,
        }

    def launched_in(self, name: str, mtime: int = 100, *, exists: bool = True) -> str:
        """Record a transcript copy whose session was started in the named directory."""
        cwd = self.home / name
        if exists:
            cwd.mkdir(parents=True)
        self.transcript({"cwd": str(cwd)}, mtime)
        return str(cwd)

    def transcript(self, entry: dict[str, str], mtime: int = 100) -> None:
        path = self.config / "projects" / str(mtime) / f"{SID}.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(entry) + "\n")
        os.utime(path, (mtime, mtime))

    def plan(self, **changed: str) -> rise.Plan:
        with (
            patch.dict(os.environ, self.env | changed, clear=True),
            patch.object(rise, "terminal_of", return_value=(TTY, True)) as terminal_of,
        ):
            planned = rise.plan(5)
        terminal_of.assert_called_once_with(800)
        return planned

    def failure(self, **changed: str) -> str:
        with self.assertRaises(SystemExit) as stop:
            self.plan(**changed)
        return str(stop.exception.code)

    def test_refuses_a_session_with_several_transcript_copies(self) -> None:
        self.launched_in("old", 100)
        self.launched_in("new", 200)
        self.assertIn("2 project folders", self.failure())

    def test_resumes_from_the_launch_directory(self) -> None:
        new = self.launched_in("new")
        planned = self.plan()
        self.assertEqual((planned.caller, planned.tty), (CALLER, TTY))
        self.assertTrue(planned.command.startswith(f"cd {new} && sleep 5 && while kill -0 800 "))
        self.assertTrue(
            planned.command.endswith(f" && CLAUDE_CONFIG_DIR={self.config} claude --resume {SID}")
        )

    def test_worktree_session_resumes_from_the_repository_root(self) -> None:
        self.launched_in("app/.claude/worktrees/fix")
        self.assertIn(f"cd {self.home}/app && ", self.plan().command)

    def test_marker_comes_from_the_environment(self) -> None:
        self.launched_in("src")
        self.assertIn('"CCC_UNATTENDED":"1"', self.plan(CCC_UNATTENDED="1").command)
        self.assertNotIn("--settings", self.plan(CCC_UNATTENDED="yes").command)

    def test_default_config_directory_is_not_spelled_out(self) -> None:
        self.launched_in("src")
        with patch.object(rise, "config_dir", return_value=self.config):
            self.assertNotIn("CLAUDE_CONFIG_DIR", self.plan(CLAUDE_CONFIG_DIR="").command)

    def test_refuses_without_a_usable_session_id(self) -> None:
        self.launched_in("src")
        for sid in ("", "../../etc", "a b"):
            with self.subTest(sid=sid):
                self.assertIn("CLAUDE_CODE_SESSION_ID", self.failure(CLAUDE_CODE_SESSION_ID=sid))

    def test_refuses_without_the_process_id_of_the_session(self) -> None:
        self.launched_in("src")
        for pid in ("", "-1", "claude"):
            with self.subTest(pid=pid):
                self.assertIn("CLAUDE_PID", self.failure(CLAUDE_PID=pid))

    def test_refuses_outside_iterm(self) -> None:
        self.launched_in("src")
        self.assertIn("ITERM_SESSION_ID", self.failure(ITERM_SESSION_ID=""))

    def test_refuses_without_a_transcript(self) -> None:
        self.assertIn("no transcript", self.failure())

    def test_refuses_a_transcript_without_a_working_directory(self) -> None:
        self.transcript({"type": "summary"})
        self.assertIn("no working directory", self.failure())

    def test_refuses_a_launch_directory_that_is_gone(self) -> None:
        self.launched_in("removed", exists=False)
        self.assertIn("is gone", self.failure())

    def test_refuses_a_directory_that_cannot_be_typed(self) -> None:
        self.launched_in("a\nb")
        self.assertIn("control characters", self.failure())


PLANNED: rise.Plan = rise.Plan(CALLER, TTY, COMMAND)


class MainTest(unittest.TestCase):
    def run_main(self, *argv: str, planned: rise.Plan = PLANNED) -> tuple[str, str]:
        out, err = io.StringIO(), io.StringIO()
        with (
            patch.object(sys, "argv", ["rise.py", *argv]),
            patch.object(rise, "plan", return_value=planned) as plan,
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            try:
                rise.main()
            except SystemExit as stop:
                err.write(str(stop.code))
        self.delays = [call.args[0] for call in plan.call_args_list]
        return out.getvalue(), err.getvalue()

    def test_dry_run_prints_the_command(self) -> None:
        out, _ = self.run_main("--dry-run", "--delay", "9")
        self.assertEqual(json.loads(out), {"caller": CALLER, "tty": TTY, "command": COMMAND})
        self.assertEqual(self.delays, [9])

    def test_rejects_a_delay_that_is_not_a_positive_number(self) -> None:
        for delay in ("0", "-3", "soon"):
            with self.subTest(delay=delay):
                self.assertIn("--delay", self.run_main("--delay", delay)[1])
                self.assertEqual(self.delays, [])

    def fake_iterm2(self, app: SimpleNamespace | None) -> ModuleType:
        module = ModuleType("iterm2")

        async def async_get_app(connection: object) -> SimpleNamespace | None:
            return app

        def run_until_complete(body: Callable[[object], Coroutine[object, object, None]]) -> None:
            asyncio.run(body(None))

        module.async_get_app = async_get_app  # type: ignore[attr-defined]
        module.run_until_complete = run_until_complete  # type: ignore[attr-defined]
        return module

    def test_restarts_with_the_default_delay(self) -> None:
        log: list[str] = []
        app = SimpleNamespace(terminal_windows=[FakeWindow(log, FakeTab(log, "PANE-1"))])
        with patch.dict(sys.modules, {"iterm2": self.fake_iterm2(app)}):
            self.run_main()
        self.assertEqual(self.delays, [5])
        self.assertEqual(log[-1], "closed PANE-1 force=True")

    def test_stops_when_iterm_returns_no_application_state(self) -> None:
        with patch.dict(sys.modules, {"iterm2": self.fake_iterm2(None)}):
            self.assertIn("application state", self.run_main()[1])


if __name__ == "__main__":
    unittest.main()
