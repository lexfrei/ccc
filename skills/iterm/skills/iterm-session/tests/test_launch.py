from __future__ import annotations

import asyncio
import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable, Coroutine
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))

import launch

if TYPE_CHECKING:
    import iterm2

CONNECTION: iterm2.Connection = cast("iterm2.Connection", None)


def as_app(fake: SimpleNamespace) -> iterm2.App:
    return cast("iterm2.App", fake)


def as_window(fake: SimpleNamespace) -> iterm2.Window:
    return cast("iterm2.Window", fake)


class LaunchTests(unittest.TestCase):
    def test_command_reads_prompt_from_file_without_typing_contents(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo with spaces"
            repo.mkdir()
            prompt_file = root / "brief 'quoted'.txt"
            prompt = "Fix #1; $(touch /tmp/not-run)\nDon't overwrite work.\tTAB\n" + "x" * 3072
            prompt_file.write_text(prompt)
            capture = root / "capture"
            bin_dir = root / "bin"
            bin_dir.mkdir()
            claude = bin_dir / "claude"
            claude.write_text(
                '#!/bin/sh\n{\nprintf "%s\\0" "$PWD"\n'
                'for arg in "$@"; do printf "%s\\0" "$arg"; done\n'
                '} > "$CAPTURE"\n'
            )
            claude.chmod(0o755)

            command = launch.build_command(
                str(repo),
                "fix: user's task",
                "claude-opus-5-5",
                "fix-1",
                str(prompt_file),
            )
            self.assertLess(len(command), 1024)
            env = os.environ.copy()
            env["PATH"] = str(bin_dir) + os.pathsep + env["PATH"]
            env["CAPTURE"] = str(capture)
            subprocess.run(["bash", "-c", command], check=True, env=env)

            captured = capture.read_bytes().split(b"\0")
            self.assertEqual(captured[-1], b"")
            self.assertEqual(Path(captured[0].decode()).resolve(), repo.resolve())
            self.assertEqual(
                [part.decode() for part in captured[1:-1]],
                [
                    "--name",
                    "fix: user's task",
                    "--model",
                    "claude-opus-5-5",
                    "--worktree",
                    "fix-1",
                    "--",
                    prompt,
                ],
            )
            prompt_file.write_text("short")
            self.assertEqual(
                command,
                launch.build_command(
                    str(repo),
                    "fix: user's task",
                    "claude-opus-5-5",
                    "fix-1",
                    str(prompt_file),
                ),
            )

    def test_unattended_passes_the_marker_through_settings(self) -> None:
        plain, marked = (
            launch.build_command("/repo", "task", "opus", "fix-1", "/brief", unattended=unattended)
            for unattended in (False, True)
        )
        self.assertNotIn("CCC_UNATTENDED", plain)
        argv = shlex.split(marked.split(" && ", 1)[1])
        self.assertEqual(
            argv[:-1],
            [
                "claude",
                "--name",
                "task",
                "--model",
                "opus",
                "--worktree",
                "fix-1",
                "--settings",
                '{"env":{"CCC_UNATTENDED":"1"}}',
                "--",
            ],
        )
        self.assertEqual(argv[-1], "$(cat -- /brief)")

    def test_unattended_flag_reaches_the_command(self) -> None:
        args = [
            *("launch.py", "start", "--repo", "/repo", "--name", "task"),
            *("--worktree", "fix-1", "--prompt-file", "/brief"),
            *("--window", "new", "--dry-run", "--unattended"),
        ]
        git_answers = ["/repo\n", "/repo/.git\n", "/repo/.git\n"]
        with (
            patch("sys.argv", args),
            patch.object(subprocess, "check_output", side_effect=git_answers),
            patch.object(Path, "read_text", return_value="task"),
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            launch.main()
        self.assertEqual(
            json.loads(stdout.getvalue())["command"],
            launch.build_command(
                "/repo",
                "task",
                launch.DEFAULT_MODEL,
                "fix-1",
                "/brief",
                unattended=True,
            ),
        )

    def test_worktree_requires_safe_short_slug(self) -> None:
        for value in (
            "/repo/worktree",
            "../worktree",
            "foo/bar",
            "foo\\bar",
            "",
            "a" * 65,
            "--help",
            "-name",
            ".hidden",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                launch.build_command("/repo", "name", "opus", value, "task")
        for value in ("yip-partition-367", "A" * 64, "a_B-9"):
            with self.subTest(value=value):
                command = launch.build_command("/repo", "name", "opus", value, "task")
                self.assertEqual(shlex.split(command.rsplit(" && ", 1)[1])[6], value)

    def test_invalid_worktree_fails_before_iterm_even_in_dry_run(self) -> None:
        iterm = SimpleNamespace(run_until_complete=unittest.mock.Mock())
        for extra in ((), ("--dry-run",)):
            args: list[str] = [
                "launch.py",
                "start",
                "--repo",
                "/repo",
                "--name",
                "task",
                "--worktree=/bad/path",
                "--prompt-file",
                "/brief",
                "--window",
                "new",
                *extra,
            ]
            with (
                self.subTest(dry_run=bool(extra)),
                patch("sys.argv", args),
                patch.dict("sys.modules", {"iterm2": iterm}),
                patch.object(subprocess, "check_output", return_value="/repo\n"),
                patch.object(Path, "read_text", return_value="task"),
            ):
                with self.assertRaises(ValueError):
                    launch.main()
                iterm.run_until_complete.assert_not_called()

    def test_dry_run_prints_command_without_connecting_to_iterm(self) -> None:
        iterm = SimpleNamespace(run_until_complete=unittest.mock.Mock())
        args = [
            "launch.py",
            "start",
            "--repo",
            "/repo",
            "--name",
            "task",
            "--worktree",
            "fix-1",
            "--prompt-file",
            "/brief",
            "--window",
            "new",
            "--dry-run",
        ]
        with (
            patch("sys.argv", args),
            patch.dict("sys.modules", {"iterm2": iterm}),
            patch.object(
                subprocess,
                "check_output",
                side_effect=["/repo\n", "/repo/.git\n", "/repo/.git\n"],
            ) as check_output,
            patch.object(Path, "read_text", return_value="task"),
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            launch.main()
        expected = json.dumps(
            {
                "window": "new",
                "command": launch.build_command(
                    "/repo", "task", launch.DEFAULT_MODEL, "fix-1", "/brief"
                ),
            },
            ensure_ascii=False,
        )
        self.assertEqual(stdout.getvalue().strip(), expected)
        self.assertEqual(check_output.call_count, 3)
        iterm.run_until_complete.assert_not_called()

    def test_main_resolves_relative_repo_and_prompt_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            repo.mkdir()
            prompt_file = root / "brief"
            prompt_file.write_text("task")
            iterm = SimpleNamespace(run_until_complete=unittest.mock.Mock())
            args = [
                "launch.py",
                "start",
                "--repo",
                "repo",
                "--name",
                "task",
                "--worktree",
                "fix-1",
                "--prompt-file",
                "brief",
                "--window",
                "new",
                "--dry-run",
            ]
            expected_command = (
                shlex.join(["cd", str(repo)])
                + " && "
                + shlex.join(
                    [
                        "claude",
                        "--name",
                        "task",
                        "--model",
                        launch.DEFAULT_MODEL,
                        "--worktree",
                        "fix-1",
                        "--",
                    ]
                )
                + ' "$(cat -- '
                + shlex.quote(str(prompt_file))
                + ')"'
            )
            previous = os.getcwd()
            with (
                patch("sys.argv", args),
                patch.dict("sys.modules", {"iterm2": iterm}),
                patch.object(
                    subprocess,
                    "check_output",
                    side_effect=[
                        str(repo) + "\n",
                        str(repo / ".git") + "\n",
                        str(repo / ".git") + "\n",
                    ],
                ),
                patch("sys.stdout", new_callable=io.StringIO) as stdout,
            ):
                try:
                    os.chdir(root)
                    launch.main()
                finally:
                    os.chdir(previous)
            self.assertEqual(json.loads(stdout.getvalue())["command"], expected_command)
            iterm.run_until_complete.assert_not_called()

    def test_repo_subdirectory_is_rejected_before_other_git_checks(self) -> None:
        iterm = SimpleNamespace(run_until_complete=unittest.mock.Mock())
        args = [
            "launch.py",
            "start",
            "--repo",
            "/repo/sub",
            "--name",
            "task",
            "--worktree",
            "fix-1",
            "--prompt-file",
            "/brief",
            "--window",
            "new",
            "--dry-run",
        ]
        with (
            patch("sys.argv", args),
            patch.dict("sys.modules", {"iterm2": iterm}),
            patch.object(subprocess, "check_output", return_value="/repo\n") as check_output,
            patch.object(Path, "read_text", return_value="task"),
            self.assertRaises(SystemExit),
        ):
            launch.main()
        self.assertEqual(check_output.call_count, 1)
        iterm.run_until_complete.assert_not_called()

    def test_linked_worktree_is_rejected_as_repo(self) -> None:
        iterm = SimpleNamespace(run_until_complete=unittest.mock.Mock())
        args = [
            "launch.py",
            "start",
            "--repo",
            "/repo",
            "--name",
            "task",
            "--worktree",
            "fix-1",
            "--prompt-file",
            "/brief",
            "--window",
            "new",
            "--dry-run",
        ]
        with (
            patch("sys.argv", args),
            patch.dict("sys.modules", {"iterm2": iterm}),
            patch.object(
                subprocess,
                "check_output",
                side_effect=["/repo\n", "/repo/.git/worktrees/wt\n", "/repo/.git\n"],
            ) as check_output,
            patch.object(Path, "read_text", return_value="task"),
            self.assertRaises(SystemExit),
        ):
            launch.main()
        self.assertEqual(check_output.call_count, 3)
        iterm.run_until_complete.assert_not_called()

    def test_argument_validation_covers_every_typed_value(self) -> None:
        valid = ["/repo", "name", "opus", "fix-1", "/brief"]
        for index in (0, 1, 2, 4):
            for value in ("", " "):
                with self.subTest(index=index, value=value):
                    args = valid.copy()
                    args[index] = value
                    with self.assertRaisesRegex(ValueError, "nonempty"):
                        launch.build_command(*args)
            with self.subTest(index=index, control=True):
                args = valid.copy()
                args[index] = "bad\x1bvalue"
                with self.assertRaisesRegex(ValueError, "control characters"):
                    launch.build_command(*args)

    def test_history_expansion_marker_is_rejected_in_prompt_file_path(self) -> None:
        with self.assertRaisesRegex(ValueError, "history expansion"):
            launch.build_command("/repo", "name", "opus", "fix-1", "/tmp/brief!x")

    def test_invalid_or_missing_prompt_file_fails_before_iterm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for name, content, error in (
                ("missing", None, FileNotFoundError),
                ("invalid", b"\xff", UnicodeDecodeError),
            ):
                with self.subTest(name=name):
                    prompt_file = Path(tmp) / name
                    if content is not None:
                        prompt_file.write_bytes(content)
                    iterm = SimpleNamespace(run_until_complete=unittest.mock.Mock())
                    args = [
                        "launch.py",
                        "start",
                        "--repo",
                        "/repo",
                        "--name",
                        "task",
                        "--worktree",
                        "fix-1",
                        "--prompt-file",
                        str(prompt_file),
                        "--window",
                        "new",
                        "--dry-run",
                    ]
                    with (
                        patch("sys.argv", args),
                        patch.dict("sys.modules", {"iterm2": iterm}),
                        patch.object(
                            subprocess,
                            "check_output",
                            side_effect=["/repo\n", "/repo/.git\n", "/repo/.git\n"],
                        ),
                        self.assertRaises(error),
                    ):
                        launch.main()
                    iterm.run_until_complete.assert_not_called()

    def test_control_characters_in_prompt_file_path_are_rejected_before_terminal_input(
        self,
    ) -> None:
        for control in ("\x1b", "\t", "\n", "\r", "\x00", "\x03", "\x7f"):
            with self.assertRaisesRegex(ValueError, "control characters"):
                launch.build_command("/repo", "name", "opus", "fix-1", "task" + control)

    def test_typed_command_must_fit_canonical_line_limit(self) -> None:
        one = launch.build_command("/repo", "x", "opus", "fix-1", "/brief")
        name = "x" * (1023 - len(one.encode("utf-8")) + 1)
        self.assertEqual(
            len(launch.build_command("/repo", name, "opus", "fix-1", "/brief").encode("utf-8")),
            1023,
        )
        with self.assertRaisesRegex(ValueError, "1024 bytes"):
            launch.build_command("/repo", name + "x", "opus", "fix-1", "/brief")

    def test_current_window_is_callers_not_focused(self) -> None:
        other = SimpleNamespace(
            window_id="other",
            tabs=[SimpleNamespace(sessions=[SimpleNamespace(session_id="other-session")])],
        )
        own = SimpleNamespace(
            window_id="track",
            tabs=[SimpleNamespace(sessions=[SimpleNamespace(session_id="own")])],
        )
        app = SimpleNamespace(terminal_windows=[other, own], current_terminal_window=other)
        self.assertIs(launch.choose_window(as_app(app), "current", "w3t2p0:own"), own)
        self.assertIs(launch.choose_window(as_app(app), "track", "missing"), own)

    def test_missing_current_or_explicit_window_fails_without_fallback(self) -> None:
        app = SimpleNamespace(terminal_windows=[], current_terminal_window=object())
        for target in ("current", "gone"):
            with self.assertRaises(ValueError):
                launch.choose_window(as_app(app), target, "missing")
        self.assertIsNone(launch.choose_window(as_app(app), "new", "missing"))

    def test_missing_application_state_is_an_error(self) -> None:
        def run_until_complete(
            callback: Callable[[str], Coroutine[None, None, None]],
        ) -> None:
            asyncio.run(callback("connection"))

        iterm = SimpleNamespace(
            async_get_app=AsyncMock(return_value=None),
            run_until_complete=run_until_complete,
        )
        with (
            patch("sys.argv", ["launch.py", "list"]),
            patch.dict("sys.modules", {"iterm2": iterm}),
            self.assertRaisesRegex(RuntimeError, "application state"),
        ):
            launch.main()

    def test_launch_in_new_window_uses_created_session(self) -> None:
        async def run() -> None:
            child = SimpleNamespace(session_id="child", async_send_text=AsyncMock())
            window = SimpleNamespace(
                window_id="new-window",
                current_tab=SimpleNamespace(current_session=child),
            )
            iterm = SimpleNamespace(
                Window=SimpleNamespace(async_create=AsyncMock(return_value=window))
            )
            with patch.dict("sys.modules", {"iterm2": iterm}):
                result = await launch.open_session(CONNECTION, None, "command")
            iterm.Window.async_create.assert_awaited_once_with(None)
            child.async_send_text.assert_awaited_once_with("command\n", suppress_broadcast=True)
            self.assertEqual(result["window_id"], "new-window")
            self.assertEqual(result["session_id"], "child")

        asyncio.run(run())

    def test_launch_raises_when_iterm_returns_no_window_or_tab(self) -> None:
        async def run() -> None:
            iterm = SimpleNamespace(
                Window=SimpleNamespace(async_create=AsyncMock(return_value=None))
            )
            with (
                patch.dict("sys.modules", {"iterm2": iterm}),
                self.assertRaisesRegex(RuntimeError, "window"),
            ):
                await launch.open_session(CONNECTION, None, "command")
            window = SimpleNamespace(async_create_tab=AsyncMock(return_value=None))
            with self.assertRaisesRegex(RuntimeError, "tab"):
                await launch.open_session(CONNECTION, as_window(window), "command")

        asyncio.run(run())

    def test_main_passes_the_window_and_exact_command_to_open_session(self) -> None:
        window = SimpleNamespace(window_id="track", tabs=[])
        app = SimpleNamespace(terminal_windows=[window])
        result = {"status": "command_sent"}
        iterm = SimpleNamespace(
            async_get_app=AsyncMock(return_value=app),
            run_until_complete=unittest.mock.Mock(
                side_effect=lambda callback: asyncio.run(callback("connection"))
            ),
        )
        args = [
            "launch.py",
            "start",
            "--repo",
            "/repo",
            "--name",
            "task",
            "--worktree",
            "fix-1",
            "--prompt-file",
            "/brief",
            "--model",
            "sonnet",
            "--window",
            "track",
        ]
        expected_command = (
            shlex.join(["cd", "/repo"])
            + " && "
            + shlex.join(
                [
                    "claude",
                    "--name",
                    "task",
                    "--model",
                    "sonnet",
                    "--worktree",
                    "fix-1",
                    "--",
                ]
            )
            + ' "$(cat -- /brief)"'
        )
        with (
            patch("sys.argv", args),
            patch.dict("sys.modules", {"iterm2": iterm}),
            patch.object(
                subprocess,
                "check_output",
                side_effect=["/repo\n", "/repo/.git\n", "/repo/.git\n"],
            ),
            patch.object(Path, "read_text", return_value="task"),
            patch.object(
                launch, "open_session", new=AsyncMock(return_value=result)
            ) as open_session,
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            launch.main()
        iterm.async_get_app.assert_awaited_once_with("connection")
        open_session.assert_awaited_once_with("connection", window, expected_command)
        self.assertEqual(json.loads(stdout.getvalue()), result)

    def test_list_prints_windows_sessions_and_caller(self) -> None:
        child = SimpleNamespace(
            session_id="child",
            async_get_variable=AsyncMock(
                side_effect=lambda name: {"session.name": "title", "path": "/repo"}[name]
            ),
        )
        tab = SimpleNamespace(tab_id="tab", sessions=[child])
        app = SimpleNamespace(terminal_windows=[SimpleNamespace(window_id="window", tabs=[tab])])
        iterm = SimpleNamespace(
            async_get_app=AsyncMock(return_value=app),
            run_until_complete=unittest.mock.Mock(
                side_effect=lambda callback: asyncio.run(callback("connection"))
            ),
        )
        with (
            patch("sys.argv", ["launch.py", "list"]),
            patch.dict("sys.modules", {"iterm2": iterm}),
            patch.dict(os.environ, {"ITERM_SESSION_ID": "w:t:caller"}),
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
        ):
            launch.main()
        self.assertEqual(
            json.loads(stdout.getvalue()),
            {
                "caller": "w:t:caller",
                "windows": [
                    {
                        "window_id": "window",
                        "tabs": [
                            {
                                "tab_id": "tab",
                                "sessions": [
                                    {
                                        "session_id": "child",
                                        "name": "title",
                                        "path": "/repo",
                                    }
                                ],
                            }
                        ],
                    }
                ],
            },
        )

    def test_launch_sends_only_to_new_tab_and_suppresses_broadcast(self) -> None:
        async def run() -> None:
            child = SimpleNamespace(session_id="child", async_send_text=AsyncMock())
            window = SimpleNamespace(
                window_id="track",
                async_create_tab=AsyncMock(return_value=SimpleNamespace(current_session=child)),
            )
            result = await launch.open_session(
                CONNECTION, as_window(window), "cd /repo && claude --name task"
            )
            window.async_create_tab.assert_awaited_once_with(select=False)
            child.async_send_text.assert_awaited_once_with(
                "cd /repo && claude --name task\n", suppress_broadcast=True
            )
            self.assertEqual(result["session_id"], "child")
            self.assertEqual(result["status"], "command_sent")

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
