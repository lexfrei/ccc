"""Test helper: run a script's command line in this process and capture it."""

from __future__ import annotations

import contextlib
import io
import os
import runpy
import sys
from typing import NamedTuple
from unittest import mock


class Result(NamedTuple):
    code: int
    out: str
    err: str


def run_cli(script: str, *argv: str) -> Result:
    """Run a script of this directory as `python3 script argv...` would."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), script)
    out, err = io.StringIO(), io.StringIO()
    code = 0
    arguments = mock.patch.object(sys, "argv", [path, *argv])
    with arguments, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            runpy.run_path(path, run_name="__main__")
        except SystemExit as stop:
            code = stop.code if isinstance(stop.code, int) else int(stop.code is not None)
    return Result(code, out.getvalue(), err.getvalue())
