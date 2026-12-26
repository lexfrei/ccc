"""Runnable with pytest or directly: python3 test_open_windows.py"""

from __future__ import annotations

import asyncio
import io
import json
import tempfile
import unittest
from collections.abc import Callable, Coroutine
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import open_windows


class FakeTab:
    def __init__(self) -> None:
        self.typed: list[str] = []
        self.sessions = [self]

    async def async_send_text(self, text: str) -> None:
        self.typed.append(text)


class FakeWindow:
    def __init__(self, window_id: str, *, refuses_tabs: bool) -> None:
        self.window_id = window_id
        self.refuses_tabs = refuses_tabs
        self.tabs = [FakeTab()]
        self.fullscreen = False

    async def async_set_fullscreen(self, fullscreen: bool) -> None:
        self.fullscreen = fullscreen

    async def async_create_tab(self) -> FakeTab | None:
        if self.refuses_tabs:
            return None
        self.tabs.append(FakeTab())
        return self.tabs[-1]


class FakeITerm:
    """An iTerm2 whose new window has tabs only in the copy the app lists after a refresh."""

    def __init__(self, missing: str = "") -> None:
        self.missing = missing
        self.created: list[FakeWindow] = []
        self.listed: dict[str, FakeWindow] = {}
        self.Window = SimpleNamespace(async_create=self.async_create)

    async def async_create(self, connection: str) -> SimpleNamespace | None:
        assert connection == "connection"
        if self.missing == "window":
            return None
        window_id = f"w{len(self.created)}"
        self.created.append(FakeWindow(window_id, refuses_tabs=self.missing == "tab"))
        return SimpleNamespace(window_id=window_id, tabs=[])

    async def async_get_app(self, connection: str) -> FakeITerm | None:
        assert connection == "connection"
        return None if self.missing == "app" else self

    async def async_refresh(self) -> None:
        if self.missing != "listing":
            self.listed = {window.window_id: window for window in self.created}

    def get_window_by_id(self, window_id: str) -> FakeWindow | None:
        return self.listed.get(window_id)

    def run_until_complete(self, coroutine: Callable[[str], Coroutine[None, None, None]]) -> None:
        asyncio.run(coroutine("connection"))


def run_main(iterm: FakeITerm, *args: str, stdin: str = "") -> None:
    with (
        patch("sys.argv", ["open_windows.py", *args]),
        patch("sys.stdin", io.StringIO(stdin)),
        patch.dict("sys.modules", {"iterm2": iterm}),
    ):
        open_windows.main()


class OpenWindowsTests(unittest.TestCase):
    def test_each_window_is_fullscreen_with_one_tab_per_command(self) -> None:
        plan = json.dumps([["one", "two", "three"], ["four"]])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "plan.json"
            path.write_text(plan)
            for args, stdin in (([str(path)], ""), ([], plan)):
                with self.subTest(args=args):
                    iterm = FakeITerm()
                    run_main(iterm, *args, stdin=stdin)
                    self.assertEqual(
                        [[tab.typed for tab in window.tabs] for window in iterm.created],
                        [[["one\n"], ["two\n"], ["three\n"]], [["four\n"]]],
                    )
                    self.assertTrue(all(window.fullscreen for window in iterm.created))

    def test_an_empty_plan_opens_nothing(self) -> None:
        iterm = FakeITerm()
        run_main(iterm, stdin="[]")
        self.assertEqual(iterm.created, [])

    def test_a_plan_of_another_shape_opens_nothing(self) -> None:
        for plan in ("{}", "null", '"ls"', '["ls"]', "[[]]", "[[7]]", '[["ls"], ["ls", null]]'):
            with self.subTest(plan):
                iterm = FakeITerm()
                with self.assertRaisesRegex(SystemExit, "plan must be"):
                    run_main(iterm, stdin=plan)
                self.assertEqual(iterm.created, [])

    def test_a_plan_that_is_not_json_opens_nothing(self) -> None:
        iterm = FakeITerm()
        with self.assertRaises(ValueError):
            run_main(iterm, stdin="not json")
        self.assertEqual(iterm.created, [])

    def test_what_iterm_does_not_provide_is_named(self) -> None:
        for missing, message in (
            ("app", "application state"),
            ("window", "create a window"),
            ("listing", "does not list"),
            ("tab", "create a tab"),
        ):
            with self.subTest(missing), self.assertRaisesRegex(RuntimeError, message):
                run_main(FakeITerm(missing), stdin='[["one", "two"]]')


if __name__ == "__main__":
    unittest.main()
