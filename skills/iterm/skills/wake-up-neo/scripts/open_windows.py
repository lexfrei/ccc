#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["iterm2"]
# ///
"""Open one fullscreen iTerm2 window per group, one tab per command.

Reads the plan from the file given as the only argument, or from stdin:
a JSON array of windows, each an array of shell command strings.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import iterm2


def parse_plan(raw: str) -> list[list[str]]:
    plan: object = json.loads(raw)
    if not isinstance(plan, list) or not all(
        isinstance(window, list) and window and all(isinstance(command, str) for command in window)
        for window in plan
    ):
        sys.exit("plan must be a JSON array of non-empty arrays of command strings")
    return plan


async def open_window(connection: iterm2.Connection, app: iterm2.App, commands: list[str]) -> None:
    import iterm2

    created = await iterm2.Window.async_create(connection)
    if created is None:
        raise RuntimeError("iTerm2 did not create a window")
    # The object async_create returns has no tabs yet; the app's copy does.
    await app.async_refresh()
    window = app.get_window_by_id(created.window_id)
    if window is None:
        raise RuntimeError("iTerm2 does not list the window it created")
    await window.async_set_fullscreen(True)
    tab: iterm2.Tab | None = window.tabs[0]
    for index, command in enumerate(commands):
        if index:
            tab = await window.async_create_tab()
        if tab is None:
            raise RuntimeError("iTerm2 did not create a tab")
        await tab.sessions[0].async_send_text(command + "\n")


def main() -> None:
    plan = parse_plan(Path(sys.argv[1]).read_text() if len(sys.argv) > 1 else sys.stdin.read())
    import iterm2

    async def connected(connection: iterm2.Connection) -> None:
        app = await iterm2.async_get_app(connection)
        if app is None:
            raise RuntimeError("iTerm2 did not return its application state")
        for commands in plan:
            await open_window(connection, app, commands)

    iterm2.run_until_complete(connected)


if __name__ == "__main__":
    main()
