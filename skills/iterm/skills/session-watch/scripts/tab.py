#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["iterm2"]
# ///
"""Read the iTerm2 tab of a running Claude Code session, or answer the prompt in it."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import subprocess
import sys
from typing import TYPE_CHECKING

from watch import ListingError, Session, list_sessions

if TYPE_CHECKING:
    import iterm2

KEYS: dict[str, str] = {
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
} | {digit: digit for digit in "0123456789"}
# Anything else may close the prompt, and what is typed next would answer an unread one.
STAYS_IN_PROMPT: frozenset[str] = frozenset(
    KEYS[name] for name in ("up", "down", "left", "right", "tab", "space", "backspace")
)
# Sent back to back, a key can be read as part of the text or of an escape sequence.
BETWEEN_INPUTS_SECONDS: float = 0.3
# A background tab was seen redrawing about 3 s after the key had been handled.
REDRAW_TIMEOUT_SECONDS: float = 10.0
REDRAW_POLL_SECONDS: float = 0.25
SETTLE_SECONDS: float = 1.0


def find_target(session_id: str | None, pid: int | None) -> tuple[Session, int]:
    try:
        sessions = list_sessions()
    except ListingError as error:
        sys.exit(f"cannot list sessions: {error}")
    # One conversation can be open in two processes; the waiting one is the one to answer.
    for session in sorted(sessions, key=lambda s: not s.waiting):
        matches = session.pid == pid if pid is not None else session.session_id == session_id
        if matches and session.pid:
            return session, session.pid
    sys.exit("no listed session with a running process matches")


def terminal_of(pid: int) -> tuple[str, bool]:
    """Return the terminal device of a process and whether it is in the foreground."""
    done = subprocess.run(
        ["ps", "-o", "tty=,stat=", "-p", str(pid)],
        check=False,
        capture_output=True,
        text=True,
    )
    fields = done.stdout.split()
    if len(fields) != 2 or fields[0].startswith("?"):
        sys.exit(f"process {pid} has no terminal")
    tty, state = fields
    return "/dev/" + tty, "+" in state


async def find_tab(app: iterm2.App, tty: str) -> iterm2.Session:
    for window in app.terminal_windows:
        for tab in window.tabs:
            for session in tab.all_sessions:
                if await session.async_get_variable("tty") == tty:
                    return session
    sys.exit(f"no iTerm2 tab owns {tty}")


async def read_screen(session: iterm2.Session) -> str:
    contents = await session.async_get_screen_contents()
    lines = [
        contents.line(index).string.replace("\x00", " ").rstrip()
        for index in range(contents.number_of_lines)
    ]
    return "\n".join(lines).strip("\n")


def screen_id(screen: str) -> str:
    # Claude Code blinks this marker beside a call that waits for approval.
    steady = screen.replace("⏺", " ")
    return hashlib.sha256(steady.encode()).hexdigest()[:12]


def show(screen: str) -> None:
    print(screen, f"--- screen {screen_id(screen)} ---", sep="\n", flush=True)


async def screen_after(session: iterm2.Session, before: str) -> str:
    for _ in range(int(REDRAW_TIMEOUT_SECONDS / REDRAW_POLL_SECONDS)):
        if screen_id(await read_screen(session)) != screen_id(before):
            await asyncio.sleep(SETTLE_SECONDS)
            return await read_screen(session)
        await asyncio.sleep(REDRAW_POLL_SECONDS)
    print(f"the screen did not change in {REDRAW_TIMEOUT_SECONDS:g} s", file=sys.stderr)
    return before


async def send(session: iterm2.Session, inputs: list[str], expected_screen: str | None) -> None:
    before = await read_screen(session)
    print("--- before ---")
    show(before)
    if expected_screen is not None and expected_screen != screen_id(before):
        sys.exit("nothing sent: the screen is not the one you read, so read it again")
    for text in inputs:
        await session.async_send_text(text, suppress_broadcast=True)
        await asyncio.sleep(BETWEEN_INPUTS_SECONDS)
    after = await screen_after(session, before)
    print("--- after ---")
    show(after)


def stays_in_prompt(typed: str) -> bool:
    return typed in STAYS_IN_PROMPT or (len(typed) > 1 and typed.isprintable())


def printable(text: str) -> str:
    if not text or not text.isprintable():
        raise argparse.ArgumentTypeError("must be nonempty and printable; use --key for keys")
    return text


def key(name: str) -> str:
    if name not in KEYS:
        raise argparse.ArgumentTypeError("unknown key, choose from " + ", ".join(KEYS))
    return KEYS[name]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read or answer the iTerm2 tab of a running Claude Code session."
    )
    commands = parser.add_subparsers(dest="action", required=True)
    screen = commands.add_parser("screen", help="print the visible screen")
    answer = commands.add_parser(
        "send", help="type into the tab, printing the screen before and after"
    )
    for command in (screen, answer):
        target = command.add_mutually_exclusive_group(required=True)
        target.add_argument("--session-id")
        target.add_argument("--pid", type=int)
    answer.add_argument(
        "--text",
        dest="inputs",
        action="append",
        type=printable,
        help="literal text; repeatable, sent in command-line order with --key",
    )
    answer.add_argument(
        "--key",
        dest="inputs",
        action="append",
        type=key,
        help=f"one of {', '.join(KEYS)}; repeatable",
    )
    answer.add_argument(
        "--screen",
        help="id of the screen being answered; nothing is sent if it has changed since, "
        "required without --force",
    )
    answer.add_argument(
        "--force",
        action="store_true",
        help="send even when the session is not waiting on a prompt",
    )
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    sending = args.action == "send"
    if sending and not args.inputs:
        parser.error("nothing to send: pass --text or --key")
    if sending and not all(map(stays_in_prompt, args.inputs[:-1])):
        parser.error("an input that may close the prompt must be the last one")
    if sending and args.screen is None and not args.force:
        parser.error("--screen is required: pass the id printed under the screen you read")

    target, pid = find_target(args.session_id, args.pid)
    tty, foreground = terminal_of(pid)
    if sending and not foreground:
        sys.exit(
            "nothing sent: the session is not in the foreground of its terminal, "
            "so a shell would run the input"
        )
    if sending and target.status != "waiting" and not args.force:
        sys.exit(
            f"nothing sent: the session is {target.status}, "
            "not waiting on a prompt (--force overrides)"
        )
    import iterm2

    async def connected(connection: iterm2.Connection) -> None:
        app = await iterm2.async_get_app(connection)
        if app is None:
            sys.exit("iTerm2 did not return its application state")
        session = await find_tab(app, tty)
        if sending:
            await send(session, args.inputs, args.screen)
        else:
            show(await read_screen(session))

    iterm2.run_until_complete(connected)


if __name__ == "__main__":
    main()
