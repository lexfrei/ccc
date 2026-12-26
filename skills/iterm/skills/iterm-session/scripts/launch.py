#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict

if TYPE_CHECKING:
    import iterm2


DEFAULT_MODEL: str = "claude-opus-5-5"
# An exported variable would not reach teammates, which start in their own terminals.
UNATTENDED_SETTINGS: str = '{"env":{"CCC_UNATTENDED":"1"}}'


class Launched(TypedDict):
    status: str
    window_id: str
    session_id: str


class SessionInfo(TypedDict):
    session_id: str
    name: str | None
    path: str | None


class TabInfo(TypedDict):
    tab_id: str
    sessions: list[SessionInfo]


class WindowInfo(TypedDict):
    window_id: str
    tabs: list[TabInfo]


class Snapshot(TypedDict):
    caller: str
    windows: list[WindowInfo]


def build_command(
    repo: str,
    name: str,
    model: str,
    worktree: str,
    prompt_file: str,
    *,
    unattended: bool = False,
) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", worktree):
        raise ValueError(
            "--worktree must be a short slug of 1-64 ASCII letters, digits, "
            "underscores or hyphens, starting with a letter or digit; not a path"
        )
    for value in (repo, name, model, worktree, prompt_file):
        if not value.strip() or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError(
                "arguments must be nonempty and contain no terminal control characters"
            )
    if "!" in prompt_file:
        raise ValueError("prompt file path must not contain '!': history expansion in bash 3.2")
    # Fresh ptys can truncate long typed lines; only the prompt path is typed.
    argv = ["claude", "--name", name, "--model", model, "--worktree", worktree]
    if unattended:
        argv += ["--settings", UNATTENDED_SETTINGS]
    command = (
        shlex.join(["cd", repo])
        + " && "
        + shlex.join([*argv, "--"])
        + ' "$(cat -- '
        + shlex.quote(prompt_file)
        + ')"'
    )
    if len(command.encode("utf-8")) >= 1024:
        raise ValueError("typed command must be shorter than 1024 bytes")
    return command


def choose_window(app: iterm2.App, target: str, caller: str) -> iterm2.Window | None:
    if target == "new":
        return None
    caller = caller.rsplit(":", 1)[-1]
    for window in app.terminal_windows:
        if target != "current" and window.window_id == target:
            return window
        if target == "current" and any(
            s.session_id == caller for t in window.tabs for s in t.sessions
        ):
            return window
    raise ValueError(
        "target window not found; inspect windows again, do not fall back to the focused window"
    )


async def open_session(
    connection: iterm2.Connection, window: iterm2.Window | None, command: str
) -> Launched:
    if window is None:
        import iterm2

        window = await iterm2.Window.async_create(connection)
        if window is None:
            raise RuntimeError("iTerm did not create a window")
        tab = window.current_tab
    else:
        tab = await window.async_create_tab(select=False)
    session = tab.current_session if tab else None
    if session is None:
        raise RuntimeError("iTerm did not create a tab")
    await session.async_send_text(command + "\n", suppress_broadcast=True)
    return {
        "status": "command_sent",
        "window_id": window.window_id,
        "session_id": session.session_id,
    }


async def snapshot(app: iterm2.App) -> Snapshot:
    windows: list[WindowInfo] = []
    for window in app.terminal_windows:
        tabs: list[TabInfo] = []
        for tab in window.tabs:
            sessions: list[SessionInfo] = []
            for session in tab.sessions:
                sessions.append(
                    {
                        "session_id": session.session_id,
                        "name": await session.async_get_variable("session.name"),
                        "path": await session.async_get_variable("path"),
                    }
                )
            tabs.append({"tab_id": tab.tab_id, "sessions": sessions})
        windows.append({"window_id": window.window_id, "tabs": tabs})
    return {"caller": os.environ.get("ITERM_SESSION_ID", ""), "windows": windows}


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Inspect iTerm windows or launch an interactive Claude session in a new tab."
    )
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("list")
    start = commands.add_parser("start")
    for flag in ("repo", "name", "worktree", "prompt-file", "window"):
        start.add_argument("--" + flag, required=True)
    start.add_argument("--model", default=DEFAULT_MODEL)
    start.add_argument(
        "--unattended",
        action="store_true",
        help="mark the session as one where nobody is there to answer a prompt",
    )
    start.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    command = ""
    if args.action == "start":
        repo = Path(args.repo).expanduser().resolve()
        root = subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", "--show-toplevel"], text=True
        ).strip()
        if Path(root).resolve() != repo:
            parser.error("--repo must be the main checkout root")
        git_dir = subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", "--absolute-git-dir"], text=True
        ).strip()
        common_dir = subprocess.check_output(
            [
                "git",
                "-C",
                str(repo),
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            ],
            text=True,
        ).strip()
        if Path(git_dir).resolve() != Path(common_dir).resolve():
            parser.error("--repo must be the main checkout root")
        prompt_file = Path(args.prompt_file).expanduser().resolve()
        prompt_file.read_text(encoding="utf-8")  # Validate the brief before opening a terminal.
        command = build_command(
            str(repo),
            args.name,
            args.model,
            args.worktree,
            str(prompt_file),
            unattended=args.unattended,
        )
        if args.dry_run:
            print(json.dumps({"window": args.window, "command": command}, ensure_ascii=False))
            return
    import iterm2

    async def connected(connection: iterm2.Connection) -> None:
        app = await iterm2.async_get_app(connection)
        if app is None:
            raise RuntimeError("iTerm did not return its application state")
        result: Snapshot | Launched
        if args.action == "list":
            result = await snapshot(app)
        else:
            window = choose_window(app, args.window, os.environ.get("ITERM_SESSION_ID", ""))
            result = await open_session(connection, window, command)
        print(json.dumps(result, ensure_ascii=False))

    iterm2.run_until_complete(connected)


if __name__ == "__main__":
    main()
