#!/usr/bin/env python3
"""Runnable check for lint-go.sh. Needs go 1.25+ and golangci-lint v2.

Run: python3 test_lint_go.py
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Final

HOOK: Final[Path] = Path(__file__).with_name("lint-go.sh")

CONFIG: Final[str] = 'version: "2"\nlinters:\n  default: none\n  enable:\n    - govet\n'
BROKEN_CONFIG: Final[str] = (
    'version: "2"\nlinters:\n  default: none\n  enable:\n    - no-such-linter\n'
)
DIRTY: Final[str] = 'package m\n\nimport "fmt"\n\nfunc F() { fmt.Printf("%d\\n", "x") }\n'
CLEAN: Final[str] = 'package m\n\nimport "fmt"\n\nfunc F() { fmt.Println("x") }\n'


def make_module(
    tmp: str | Path, source: str, config: str = CONFIG, subdir: str = "", name: str = "mod"
) -> Path:
    """Git repo with the config at its top and a Go module in subdir; returns the module's m.go."""
    root = Path(tmp) / name
    module = root / subdir
    module.mkdir(parents=True)
    subprocess.run(
        ["git", "init", "--quiet", str(root)],
        check=True,
        env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"},
    )
    (root / ".golangci.yaml").write_text(config)
    (module / "go.mod").write_text("module example.com/m\n\ngo 1.22\n")
    path = module / "m.go"
    path.write_text(source)
    return path


def run_hook(path: str | Path, tmpdir: str, path_prefix: str | None = None) -> str:
    # golangci-lint locks $TMPDIR/golangci-lint.lock; a private TMPDIR keeps the test
    # off the real one.
    env = {**os.environ, "TMPDIR": tmpdir}
    if path_prefix:
        env["PATH"] = f"{path_prefix}:{env['PATH']}"
    result = subprocess.run(
        [str(HOOK)],
        input=json.dumps({"tool_input": {"file_path": str(path)}}),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    if not result.stdout.strip():
        return ""
    context: object = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
    assert isinstance(context, str), result.stdout
    return context


def test_lock_held_by_another_run_is_surfaced() -> None:
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as tmpdir:
        path = make_module(tmp, DIRTY)
        with open(Path(tmpdir) / "golangci-lint.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            context = run_hook(path, tmpdir)
        assert context.startswith("golangci-lint failed (exit 3)"), repr(context)
        assert "parallel golangci-lint is running" in context, repr(context)


def test_failed_run_is_surfaced() -> None:
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as tmpdir:
        path = make_module(tmp, DIRTY, config=BROKEN_CONFIG)
        context = run_hook(path, tmpdir)
        assert context.startswith("golangci-lint failed"), repr(context)
        assert "no-such-linter" in context, repr(context)


def test_run_without_json_is_surfaced() -> None:
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as tmpdir:
        path = make_module(tmp, DIRTY)
        fake = Path(tmpdir) / "golangci-lint"
        fake.write_text("#!/bin/sh\nexit 0\n")
        fake.chmod(0o755)
        context = run_hook(path, tmpdir, path_prefix=tmpdir)
        assert context.startswith("golangci-lint failed (exit 0)"), repr(context)


def test_issues_kept_when_the_run_also_logs_an_error() -> None:
    # An empty importas package makes golangci-lint log an error and exit 7 after a full report.
    config = (
        CONFIG
        + "    - importas\n  settings:\n    importas:\n      alias:\n"
        + '        - pkg: ""\n          alias: x\n'
    )
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as tmpdir:
        path = make_module(tmp, DIRTY, config=config)
        context = run_hook(path, tmpdir)
        assert "govet" in context and "m.go:5" in context, repr(context)
        assert "exit 7" in context, repr(context)


def test_clean_package_stays_silent() -> None:
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as tmpdir:
        path = make_module(tmp, CLEAN)
        assert run_hook(path, tmpdir) == ""


def test_package_excluded_by_build_tags_stays_silent() -> None:
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as tmpdir:
        path = make_module(tmp, CLEAN).parent / "gen" / "gen.go"
        path.parent.mkdir()
        path.write_text("//go:build ignore\n\npackage main\n\nfunc main() {}\n")
        context = run_hook(path, tmpdir)
        assert context == "", repr(context)
        # Same path with a lintable file next to it: the silence above comes from the build tags,
        # not a skipped run.
        (path.parent / "dirty.go").write_text(DIRTY)
        context = run_hook(path, tmpdir)
        assert "gen/dirty.go:5" in context, repr(context)


def test_module_nested_below_the_git_toplevel_is_linted() -> None:
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as tmpdir:
        path = make_module(tmp, DIRTY, subdir="sub")
        context = run_hook(path, tmpdir)
        assert "sub/m.go:5" in context, repr(context)


def test_file_reached_through_a_symlink_is_linted() -> None:
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as tmpdir:
        path = make_module(tmp, DIRTY)
        link = Path(tmp) / "link"
        link.symlink_to(path.parent)
        context = run_hook(link / path.name, tmpdir)
        assert "m.go:5" in context, repr(context)


def test_edit_at_the_module_root_lints_only_its_own_package() -> None:
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as tmpdir:
        path = make_module(tmp, CLEAN)
        sub = path.parent / "sub" / "d.go"
        sub.parent.mkdir()
        sub.write_text(DIRTY.replace("package m", "package d"))
        context = run_hook(path, tmpdir)
        assert context == "", repr(context)
        context = run_hook(sub, tmpdir)
        assert "sub/d.go:5" in context, repr(context)


def test_directory_go_wildcards_skip_stays_silent_but_its_children_do_not() -> None:
    # go skips a pattern root named testdata, ".x" or "_x", never its parents.
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as tmpdir:
        module = make_module(tmp, CLEAN).parent
        for name in ("testdata", "_scratch", ".hidden"):
            for rel, expected in ((name, ""), (f"{name}/p", f"{name}/p/x.go:5")):
                path = module / rel / "x.go"
                path.parent.mkdir(exist_ok=True)
                path.write_text(DIRTY.replace("package m", "package x"))
                context = run_hook(path, tmpdir)
                if expected:
                    assert expected in context, (rel, context)
                else:
                    assert context == "", (rel, context)


def test_symlink_from_outside_the_module_to_a_package_is_linted() -> None:
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as tmpdir:
        path = make_module(tmp, CLEAN).parent / "a" / "x.go"
        path.parent.mkdir()
        path.write_text(DIRTY.replace("package m", "package a"))
        link = Path(tmp) / "a-link"
        link.symlink_to(path.parent)
        context = run_hook(link / path.name, tmpdir)
        assert "a/x.go:5" in context, repr(context)


def test_file_outside_any_go_module_stays_silent() -> None:
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as tmpdir:
        path = make_module(tmp, DIRTY)
        (path.parent / "go.mod").unlink()
        context = run_hook(path, tmpdir)
        assert context == "", repr(context)


def test_module_root_with_a_skipped_name_is_linted() -> None:
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as tmpdir:
        path = make_module(tmp, DIRTY, subdir="_m")
        context = run_hook(path, tmpdir)
        assert "_m/m.go:5" in context, repr(context)


def test_repository_root_with_a_skipped_name_inside_an_enclosing_module_is_linted() -> None:
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as tmpdir:
        outer = Path(tmp) / "outer"
        outer.mkdir()
        (outer / "go.mod").write_text("module example.com/outer\n\ngo 1.22\n")
        path = make_module(outer, DIRTY, name="_r")
        (path.parent / "go.mod").unlink()
        context = run_hook(path, tmpdir)
        assert "m.go:5" in context, repr(context)


def test_workspace_runs_from_its_go_work_directory() -> None:
    # relative-path-mode wd resolves exclusions.paths against the working directory.
    # realpath: wd mode relativizes against the resolved cwd, a symlinked tmp would add "../" hops.
    config = CONFIG.replace('version: "2"\n', 'version: "2"\nrun:\n  relative-path-mode: wd\n')
    config += "  exclusions:\n    paths:\n      - ^svc/a/\n"
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as tmpdir:
        module = make_module(os.path.realpath(tmp), CLEAN, config=config, subdir="svc").parent
        (module.parent / "go.work").write_text("go 1.22\n\nuse ./svc\n")
        for pkg in ("a", "b"):
            (module / pkg).mkdir()
            (module / pkg / "x.go").write_text(DIRTY.replace("package m", f"package {pkg}"))
        context = run_hook(module / "a" / "x.go", tmpdir)
        assert context == "", repr(context)
        context = run_hook(module / "b" / "x.go", tmpdir)
        assert "svc/b/x.go:5" in context, repr(context)


def test_repository_config_wins_over_an_enclosing_module_config() -> None:
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as tmpdir:
        outer = Path(tmp) / "outer"
        outer.mkdir()
        (outer / "go.mod").write_text("module example.com/outer\n\ngo 1.22\n")
        (outer / ".golangci.yaml").write_text('version: "2"\nlinters:\n  default: none\n')
        path = make_module(outer, DIRTY)
        (path.parent / "go.mod").unlink()
        context = run_hook(path, tmpdir)
        assert "m.go:5" in context and "govet" in context, repr(context)


def test_toplevel_stays_the_working_directory_when_go_work_or_go_mod_is_above_it() -> None:
    # gitroot mode needs a git repo in the working directory; the excluded x.go proves the base.
    config = CONFIG.replace('version: "2"\n', 'version: "2"\nrun:\n  relative-path-mode: gitroot\n')
    config += "  exclusions:\n    paths:\n      - ^x\\.go$\n"
    for layout in ("go.work", "go.mod"):
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as tmpdir:
            outer = Path(tmp) / "outer"
            outer.mkdir()
            path = make_module(outer, DIRTY, config=config)
            if layout == "go.work":
                (outer / "go.work").write_text("go 1.22\n\nuse ./mod\n")
            else:
                (outer / "go.mod").write_text("module example.com/outer\n\ngo 1.22\n")
                (path.parent / "go.mod").unlink()
            (path.parent / "x.go").write_text(DIRTY.replace("func F()", "func G()"))
            context = run_hook(path, tmpdir)
            assert "m.go:5" in context and "x.go" not in context, (layout, context)


def test_go_mod_ignore_paths_stay_silent() -> None:
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as tmpdir:
        module = make_module(tmp, CLEAN).parent
        # /pkg/foo is the leading-slash case from go's own cmd/go/testdata/script/list_ignore.txt.
        ignore = "ignore (\n\t./gen/\n\tthird\n\t/pkg/foo\n)\n"
        (module / "go.mod").write_text("module example.com/m\n\ngo 1.25\n\n" + ignore)
        cases = (
            ("gen/p", ""),
            ("a/third/p", ""),
            ("b/gen", "b/gen/x.go:5"),
            ("pkg/foo", ""),
            ("x/pkg/foo", ""),
            ("pkg/foobar", "pkg/foobar/x.go:5"),
        )
        for rel, expected in cases:
            path = module / rel / "x.go"
            path.parent.mkdir(parents=True)
            path.write_text(DIRTY.replace("package m", "package x"))
            context = run_hook(path, tmpdir)
            if expected:
                assert expected in context, (rel, context)
            else:
                assert context == "", (rel, context)


def test_skips_follow_the_directory_as_the_file_path_names_it() -> None:
    # go judges a pattern root by the name it is given, not by a symlink's target.
    # realpath: only a path that lies under the toplevel as written keeps its own names.
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as tmpdir:
        module = make_module(os.path.realpath(tmp), CLEAN).parent
        (module / "go.mod").write_text("module example.com/m\n\ngo 1.25\n\nignore ./gen\n")
        for real, link in (("pkg/testdata", "fixtures"), ("real2", "_l2"), ("gen/p", "a")):
            (module / real).mkdir(parents=True)
            (module / real / "x.go").write_text(DIRTY.replace("package m", "package x"))
            (module / link).symlink_to(module / real)
        named = {
            "fixtures": True,
            "pkg/testdata": False,
            "_l2": False,
            "real2": True,
            "a/p": True,
            "gen/p": False,
        }
        (module / "a").unlink()
        (module / "a").symlink_to(module / "gen")
        for rel, linted in named.items():
            context = run_hook(module / rel / "x.go", tmpdir)
            if linted:
                assert "x.go:5" in context and "govet" in context, (rel, context)
            else:
                assert context == "", (rel, context)


def test_dot_segments_in_file_path_are_not_a_skipped_name() -> None:
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as tmpdir:
        path = make_module(os.path.realpath(tmp), CLEAN).parent / "c" / "x.go"
        path.parent.mkdir()
        path.write_text(DIRTY.replace("package m", "package c"))
        context = run_hook(f"{path.parent}/./{path.name}", tmpdir)
        assert "c/x.go:5" in context, repr(context)
        (path.parent / "p").mkdir()
        context = run_hook(f"{path.parent}/p/../{path.name}", tmpdir)
        assert "c/x.go:5" in context, repr(context)


def test_module_missing_from_go_work_is_linted_on_its_own() -> None:
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as tmpdir:
        path = make_module(tmp, DIRTY, subdir="tools")
        root = path.parent.parent
        (root / "a").mkdir()
        (root / "a" / "go.mod").write_text("module example.com/a\n\ngo 1.22\n")
        (root / "a" / "a.go").write_text("package a\n")
        (root / "go.work").write_text("go 1.22\n\nuse ./a\n")
        context = run_hook(path, tmpdir)
        assert "tools/m.go:5" in context, repr(context)


def test_symlink_into_another_module_is_judged_on_its_resolved_path() -> None:
    # go's InDir falls back to the resolved path; the "T" above the repo must not match "ignore T".
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as tmpdir:
        top = Path(os.path.realpath(tmp)) / "T"
        top.mkdir()
        tools = make_module(top, CLEAN).parent / "tools"
        tools.mkdir()
        (tools / "go.mod").write_text("module example.com/tools\n\ngo 1.25\n\nignore T\n")
        (tools / "x.go").write_text(DIRTY.replace("package m", "package tools"))
        (tools.parent / "tl").symlink_to(tools)
        context = run_hook(tools.parent / "tl" / "x.go", tmpdir)
        assert "x.go:5" in context and "govet" in context, repr(context)
        # The resolved path also decides the ignore paths of the module the symlink enters.
        (tools / "go.mod").write_text("module example.com/tools\n\ngo 1.25\n\nignore ./gen\n")
        (tools / "gen").mkdir()
        (tools / "gen" / "x.go").write_text(DIRTY.replace("package m", "package gen"))
        (tools.parent / "g").symlink_to(tools / "gen")
        context = run_hook(tools.parent / "g" / "x.go", tmpdir)
        assert context == "", repr(context)


def test_dot_segments_are_cleaned_before_the_name_check() -> None:
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as tmpdir:
        path = make_module(os.path.realpath(tmp), CLEAN).parent / "_c" / "x.go"
        path.parent.mkdir()
        path.write_text(DIRTY.replace("package m", "package c"))
        context = run_hook(f"{path.parent}/./{path.name}", tmpdir)
        assert context == "", repr(context)
        (path.parent / "p").mkdir()
        context = run_hook(f"{path.parent}/p/../{path.name}", tmpdir)
        assert context == "", repr(context)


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
