#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["iterm2"]
# ///
"""Open one fullscreen iTerm2 window per group, one tab per command.

Reads the plan from the file given as the only argument, or from stdin:
a JSON array of windows, each an array of shell command strings.
"""

import json
import sys

import iterm2


async def open_plan(connection, plan):
    app = await iterm2.async_get_app(connection)
    for commands in plan:
        window = await iterm2.Window.async_create(connection)
        # The object async_create returns has no tabs yet; the app's copy does.
        await app.async_refresh()
        window = app.get_window_by_id(window.window_id)
        await window.async_set_fullscreen(True)
        session = window.tabs[0].sessions[0]
        for index, command in enumerate(commands):
            if index:
                session = (await window.async_create_tab()).sessions[0]
            await session.async_send_text(command + "\n")


def main():
    source = open(sys.argv[1]) if len(sys.argv) > 1 else sys.stdin
    plan = json.load(source)
    if not (isinstance(plan, list) and all(isinstance(w, list) and w and all(isinstance(c, str) for c in w) for w in plan)):
        sys.exit("plan must be a JSON array of non-empty arrays of command strings")
    iterm2.run_until_complete(lambda connection: open_plan(connection, plan))


if __name__ == "__main__":
    main()
