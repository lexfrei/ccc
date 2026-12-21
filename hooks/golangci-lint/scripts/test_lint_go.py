#!/usr/bin/env python3
"""Runnable check for lint-go.sh. Needs go and golangci-lint. Run: python3 test_lint_go.py"""

import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HOOK = Path(__file__).with_name("lint-go.sh")

CONFIG = 'version: "2"\nlinters:\n  default: none\n  enable:\n    - govet\n'
BROKEN_CONFIG = 'version: "2"\nlinters:\n  default: none\n  enable:\n    - no-such-linter\n'
DIRTY = 'package m\n\nimport "fmt"\n\nfunc F() { fmt.Printf("%d\\n", "x") }\n'
CLEAN = 'package m\n\nimport "fmt"\n\nfunc F() { fmt.Println("x") }\n'


def make_module(tmp, source, config=CONFIG):
    # realpath: git reports /private/var/... on macOS, the hook strips that prefix from file_path.
    root = Path(os.path.realpath(tmp)) / "mod"
    root.mkdir()
    subprocess.run(["git", "init", "--quiet", str(root)], check=True,
                   env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"})
    (root / "go.mod").write_text("module example.com/m\n\ngo 1.22\n")
    (root / ".golangci.yaml").write_text(config)
    path = root / "m.go"
    path.write_text(source)
    return path


def run_hook(path, tmpdir, path_prefix=None):
    # golangci-lint locks $TMPDIR/golangci-lint.lock; a private TMPDIR keeps the test off the real one.
    env = {**os.environ, "TMPDIR": tmpdir}
    if path_prefix:
        env["PATH"] = f"{path_prefix}:{env['PATH']}"
    result = subprocess.run([str(HOOK)], input=json.dumps({"tool_input": {"file_path": str(path)}}),
                            env=env, capture_output=True, text=True,
                            timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    if not result.stdout.strip():
        return ""
    return json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]


def test_lock_held_by_another_run_is_surfaced():
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as tmpdir:
        path = make_module(tmp, DIRTY)
        with open(Path(tmpdir) / "golangci-lint.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            context = run_hook(path, tmpdir)
        assert context.startswith("golangci-lint failed (exit 3)"), repr(context)
        assert "parallel golangci-lint is running" in context, repr(context)


def test_failed_run_is_surfaced():
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as tmpdir:
        path = make_module(tmp, DIRTY, config=BROKEN_CONFIG)
        context = run_hook(path, tmpdir)
        assert context.startswith("golangci-lint failed"), repr(context)
        assert "no-such-linter" in context, repr(context)


def test_run_without_json_is_surfaced():
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as tmpdir:
        path = make_module(tmp, DIRTY)
        fake = Path(tmpdir) / "golangci-lint"
        fake.write_text("#!/bin/sh\nexit 0\n")
        fake.chmod(0o755)
        context = run_hook(path, tmpdir, path_prefix=tmpdir)
        assert context.startswith("golangci-lint failed (exit 0)"), repr(context)


def test_issues_kept_when_the_run_also_logs_an_error():
    # An empty importas package makes golangci-lint log an error and exit 7 after a full report.
    config = CONFIG + '    - importas\n  settings:\n    importas:\n      alias:\n        - pkg: ""\n          alias: x\n'
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as tmpdir:
        path = make_module(tmp, DIRTY, config=config)
        context = run_hook(path, tmpdir)
        assert "govet" in context and "m.go:5" in context, repr(context)
        assert "exit 7" in context, repr(context)


def test_clean_package_stays_silent():
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as tmpdir:
        path = make_module(tmp, CLEAN)
        assert run_hook(path, tmpdir) == ""


def test_package_excluded_by_build_tags_stays_silent():
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as tmpdir:
        path = make_module(tmp, CLEAN).parent / "gen" / "gen.go"
        path.parent.mkdir()
        path.write_text("//go:build ignore\n\npackage main\n\nfunc main() {}\n")
        context = run_hook(path, tmpdir)
        assert context == "", repr(context)
        # Same path with a lintable file next to it: the silence above came from exit 5, not a skipped run.
        (path.parent / "dirty.go").write_text(DIRTY)
        context = run_hook(path, tmpdir)
        assert "gen/dirty.go:5" in context, repr(context)


if __name__ == "__main__":
    for tool in ("go", "golangci-lint"):
        if not shutil.which(tool):
            sys.exit(f"{tool} not on PATH")
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok   {name}")
            except AssertionError as exc:
                failures += 1
                print(f"FAIL {name}: {exc}")
    sys.exit(1 if failures else 0)
