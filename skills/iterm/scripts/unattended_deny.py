#!/usr/bin/env python3
"""PermissionRequest hook: refuse the prompt when nobody is there to answer it."""

import json
import os
import sys
from dataclasses import dataclass
from typing import Final, Literal, TypedDict

MESSAGE: Final[str] = (
    "No human is watching this session, so this permission prompt was refused automatically. "
    "Do not retry the same call. A removal is usually stopped because its target cannot be "
    "checked before it runs; naming the path literally satisfies that check and is the expected "
    "fix, not a way around it. Use a literal path instead of a variable or a substitution, for "
    'example `cd "$dir" && rm ./file`, or print the paths first and then remove them by name. '
    "For any other call, continue in a way that needs no approval. If the action genuinely needs "
    "a human decision, stop and report it to the manager."
)

# These tools raise the same event to get an answer from a human, not a permission.
ASKS_FOR_ANSWER: Final[frozenset[str]] = frozenset({"AskUserQuestion", "ExitPlanMode"})


class Decision(TypedDict):
    behavior: Literal["deny"]
    message: str


class HookSpecificOutput(TypedDict):
    hookEventName: Literal["PermissionRequest"]
    decision: Decision


class HookOutput(TypedDict):
    hookSpecificOutput: HookSpecificOutput


DENIAL: Final[HookOutput] = {
    "hookSpecificOutput": {
        "hookEventName": "PermissionRequest",
        "decision": {"behavior": "deny", "message": MESSAGE},
    }
}


@dataclass(frozen=True)
class Request:
    tool_name: str = ""
    agent_id: str = ""


def read_input() -> bytes:
    # Python sets sys.stdin to None when the descriptor is closed.
    if sys.stdin is None:
        return b""
    try:
        return sys.stdin.buffer.read()
    except OSError:
        return b""


def parse(raw: bytes) -> Request:
    """Fields that are absent or malformed come back empty."""
    try:
        event: object = json.loads(raw)
    except (ValueError, RecursionError):
        return Request()
    if not isinstance(event, dict):
        return Request()
    tool_name: object = event.get("tool_name")
    agent_id: object = event.get("agent_id")
    return Request(
        tool_name=tool_name if isinstance(tool_name, str) else "",
        agent_id=agent_id if isinstance(agent_id, str) else "",
    )


def should_deny(marker: str, request: Request) -> bool:
    if request.tool_name in ASKS_FOR_ANSWER:
        return False
    return marker == "1" or (marker == "agents" and request.agent_id != "")


def main() -> None:
    marker = os.environ.get("CCC_UNATTENDED", "")
    if should_deny(marker, parse(read_input())):
        print(json.dumps(DENIAL))


if __name__ == "__main__":
    main()
