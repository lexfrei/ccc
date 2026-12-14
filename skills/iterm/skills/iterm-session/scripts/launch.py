#!/usr/bin/env python3
import argparse
import json
import os
import re
import shlex
import subprocess
from pathlib import Path


DEFAULT_MODEL = "claude-opus-5-5"


def build_command(repo, name, model, worktree, prompt_file):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", worktree):
        raise ValueError("--worktree must be a short slug of 1–64 ASCII letters, digits, underscores or hyphens, starting with a letter or digit; not a path")
    for value in (repo, name, model, worktree, prompt_file):
        if not value.strip() or any(ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError("arguments must be nonempty and contain no terminal control characters")
    if "!" in prompt_file:
        raise ValueError("prompt file path must not contain '!': history expansion in bash 3.2")
    # Fresh ptys can truncate long typed lines; only the prompt path is typed.
    launch = shlex.join(["claude", "--name", name, "--model", model, "--worktree", worktree, "--"])
    command = shlex.join(["cd", repo]) + " && " + launch + ' "$(cat -- ' + shlex.quote(prompt_file) + ')"'
    if len(command.encode("utf-8")) >= 1024:
        raise ValueError("typed command must be shorter than 1024 bytes")
    return command


def choose_window(app, target, caller):
    if target == "new":
        return None
    caller = caller.rsplit(":", 1)[-1]
    for window in app.terminal_windows:
        if target != "current" and window.window_id == target:
            return window
        if target == "current" and any(s.session_id == caller for t in window.tabs for s in t.sessions):
            return window
    raise ValueError("target window not found; inspect windows again, do not fall back to the focused window")


async def open_session(connection, window, command):
    if window is None:
        import iterm2
        window = await iterm2.Window.async_create(connection)
        if window is None:
            raise RuntimeError("iTerm did not create a window")
        session = window.current_tab.current_session
    else:
        tab = await window.async_create_tab(select=False)
        if tab is None:
            raise RuntimeError("iTerm did not create a tab")
        session = tab.current_session
    await session.async_send_text(command + "\n", suppress_broadcast=True)
    return {"status": "command_sent", "window_id": window.window_id, "session_id": session.session_id}


async def snapshot(app):
    result = []
    for window in app.terminal_windows:
        tabs = []
        for tab in window.tabs:
            sessions = []
            for session in tab.sessions:
                sessions.append({
                    "session_id": session.session_id,
                    "name": await session.async_get_variable("session.name"),
                    "path": await session.async_get_variable("path"),
                })
            tabs.append({"tab_id": tab.tab_id, "sessions": sessions})
        result.append({"window_id": window.window_id, "tabs": tabs})
    return {"caller": os.environ.get("ITERM_SESSION_ID", ""), "windows": result}


def main():
    parser = argparse.ArgumentParser(description="Inspect iTerm windows or launch an interactive Claude session in a new tab.")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("list")
    start = commands.add_parser("start")
    for flag in ("repo", "name", "worktree", "prompt-file", "window"):
        start.add_argument("--" + flag, required=True)
    start.add_argument("--model", default=DEFAULT_MODEL)
    start.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    command = None
    if args.action == "start":
        repo = Path(args.repo).expanduser().resolve()
        root = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "--show-toplevel"], text=True).strip()
        if Path(root).resolve() != repo:
            parser.error("--repo must be the main checkout root")
        git_dir = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "--absolute-git-dir"], text=True).strip()
        common_dir = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "--path-format=absolute", "--git-common-dir"], text=True).strip()
        if Path(git_dir).resolve() != Path(common_dir).resolve():
            parser.error("--repo must be the main checkout root")
        prompt_file = Path(args.prompt_file).expanduser().resolve()
        prompt_file.read_text(encoding="utf-8")  # Validate the brief before opening a terminal.
        command = build_command(str(repo), args.name, args.model, args.worktree, str(prompt_file))
        if args.dry_run:
            print(json.dumps({"window": args.window, "command": command}, ensure_ascii=False))
            return
    import iterm2

    async def connected(connection):
        app = await iterm2.async_get_app(connection)
        if args.action == "list":
            result = await snapshot(app)
        else:
            window = choose_window(app, args.window, os.environ.get("ITERM_SESSION_ID", ""))
            result = await open_session(connection, window, command)
        print(json.dumps(result, ensure_ascii=False))

    iterm2.run_until_complete(connected)


if __name__ == "__main__":
    main()
