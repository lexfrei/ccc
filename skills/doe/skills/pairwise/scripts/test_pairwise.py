"""Runnable with pytest or directly: python3 test_pairwise.py"""

from __future__ import annotations

import contextlib
import io
import json
import re
import runpy
import sys
from typing import Final
from unittest import mock

import pairwise
from pairwise import generate, parse_excludes, parse_spec, render, verify

SCRIPT: Final = pairwise.__file__

MIXED: Final = {
    "net": ["fast", "slow", "flaky", "off"],
    "browser": ["chrome", "firefox", "safari"],
    "os": ["linux", "macos"],
    "cache": ["cold", "warm"],
}


def test_covers_all_pairs() -> None:
    assert verify(generate(MIXED), MIXED) == []


def test_row_count_bounds() -> None:
    rows = generate(MIXED)
    # Lower bound: the two largest factors alone need 4*3 rows.
    assert 12 <= len(rows) < 48


def test_deterministic() -> None:
    assert generate(MIXED) == generate(MIXED)


def test_every_level_appears() -> None:
    rows = generate(MIXED)
    for name, levels in MIXED.items():
        assert {row[name] for row in rows} == set(levels)


def test_verify_detects_gap() -> None:
    rows = generate(MIXED)
    assert verify(rows[:-1], MIXED) != []


def test_two_factors_is_full_factorial() -> None:
    spec = {"a": ["1", "2"], "b": ["x", "y", "z"]}
    rows = generate(spec)
    assert len(rows) == 6
    assert verify(rows, spec) == []


def test_parse_spec() -> None:
    parsed = parse_spec(["os=linux,macos", "node=18,20,22"])
    assert parsed == {"os": ["linux", "macos"], "node": ["18", "20", "22"]}
    for bad in (
        ["os=linux"],
        ["os=linux,macos"],
        ["os=linux,macos", "os=a,b"],
        ["os=linux,macos", "node=18,18"],
        ["=a,b", "os=linux,macos"],
    ):
        try:
            parse_spec(bad)
        except ValueError:
            continue
        raise AssertionError(f"accepted invalid spec: {bad}")


CONSTRAINED: Final = {
    "browser": ["chrome", "firefox", "safari"],
    "os": ["linux", "macos"],
    "net": ["fast", "slow", "flaky"],
}
NO_SAFARI_ON_LINUX: Final = [{"browser": "safari", "os": "linux"}]


def test_restarts_never_lose_to_a_single_pass() -> None:
    for spec in (MIXED, CONSTRAINED, {f"f{i}": ["0", "1"] for i in range(11)}):
        assert len(generate(spec)) <= len(generate(spec, restarts=1))


def test_excluded_combination_never_runs() -> None:
    rows = generate(CONSTRAINED, NO_SAFARI_ON_LINUX)
    assert verify(rows, CONSTRAINED, NO_SAFARI_ON_LINUX) == []
    assert not [r for r in rows if r["browser"] == "safari" and r["os"] == "linux"]
    # Everything the constraint does not forbid is still covered.
    assert {(r["browser"], r["net"]) for r in rows} == {
        (b, n) for b in CONSTRAINED["browser"] for n in CONSTRAINED["net"]
    }


def test_verify_flags_an_illegal_row() -> None:
    rows = generate(CONSTRAINED, NO_SAFARI_ON_LINUX)
    rows[0] = dict(rows[0], browser="safari", os="linux")
    assert verify(rows, CONSTRAINED, NO_SAFARI_ON_LINUX) != []


def test_parse_excludes() -> None:
    assert parse_excludes(["browser=safari & os=linux"], CONSTRAINED) == [
        {"browser": "safari", "os": "linux"}
    ]
    for bad in (
        ["browser=safari"],
        ["browser=opera & os=linux"],
        ["shell=zsh & os=linux"],
        ["browser=safari & browser=chrome"],
        ["browser & os=linux"],
    ):
        try:
            parse_excludes(bad, CONSTRAINED)
        except ValueError:
            continue
        raise AssertionError(f"accepted invalid exclude: {bad}")


def test_impossible_constraints_are_rejected() -> None:
    spec = {"a": ["1", "2"], "b": ["x", "y"]}
    forbidden = parse_excludes(["a=1 & b=x", "a=1 & b=y", "a=2 & b=x", "a=2 & b=y"], spec)
    try:
        generate(spec, forbidden)
    except ValueError:
        return
    raise AssertionError("accepted constraints with no runnable combination")


def test_render_escapes_pipes() -> None:
    spec = {"a": ["x|y", "z"], "b": ["1", "2"]}
    sheet = render(generate(spec), spec)
    assert "x\\|y" in sheet
    for line in sheet.splitlines():
        if line.startswith("|"):
            # Run + factors + Result columns, so one more pipe than columns.
            assert len(re.findall(r"(?<!\\)\|", line)) == len(spec) + 3


def cli(*argv: str) -> tuple[int, str, str]:
    """Exit code, stdout and stderr of `python3 pairwise.py argv...`."""
    out, err = io.StringIO(), io.StringIO()
    code = 0
    arguments = mock.patch.object(sys, "argv", [SCRIPT, *argv])
    with arguments, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            runpy.run_path(SCRIPT, run_name="__main__")
        except SystemExit as stop:
            code = stop.code if isinstance(stop.code, int) else int(stop.code is not None)
    return code, out.getvalue(), err.getvalue()


def test_cli_prints_the_sheet() -> None:
    code, out, err = cli("os=linux,macos", "node=18,20")
    assert (code, err) == (0, "")
    assert out.startswith("| Run | os | node | Result |\n| --- | --- | --- | --- |\n| 1 | ")
    assert out.endswith("\n\n4 runs, all reachable pairs covered (full factorial: 4)\n")


def test_cli_emits_json_and_honours_excludes() -> None:
    spec = ("os=linux,macos", "browser=chrome,safari")
    code, out, _ = cli(*spec, "--exclude", "os=linux & browser=safari", "--json")
    sheet = json.loads(out)
    assert code == 0
    assert sheet["factors"] == {"os": ["linux", "macos"], "browser": ["chrome", "safari"]}
    assert len(sheet["runs"]) == 3
    assert {"os": "linux", "browser": "safari"} not in sheet["runs"]


def test_cli_reports_a_bad_spec() -> None:
    assert cli("os=linux,macos") == (2, "", "error: need at least 2 factors\n")


def test_an_array_that_fails_verification_is_not_printed() -> None:
    with mock.patch.object(pairwise, "verify", return_value=["row 1 is wrong"]):
        try:
            pairwise.main(["os=linux,macos", "node=18,20"])
        except AssertionError as error:
            assert "generator bug" in str(error)
            return
    raise AssertionError("printed an array that failed verification")


def test_a_pair_blocked_by_every_level_of_a_third_factor_is_unreachable() -> None:
    spec = {"a": ["1", "2"], "b": ["x", "y"], "c": ["p", "q"]}
    forbidden = parse_excludes(["a=1 & b=x & c=p", "a=1 & b=x & c=q"], spec)
    rows = generate(spec, forbidden)
    assert verify(rows, spec, forbidden) == []
    assert not [row for row in rows if row["a"] == "1" and row["b"] == "x"]


def test_line_breaks_in_levels_do_not_break_the_table() -> None:
    spec = {"a": ["two\nlines", "z"], "b": ["1", "2"]}
    table = [line for line in render(generate(spec), spec).splitlines() if line.startswith("|")]
    assert len(table) == 6
    assert any("| two lines |" in line for line in table)


def test_a_search_without_passes_is_refused() -> None:
    for restarts in ("0", "-3"):
        code, out, err = cli("os=linux,macos", "node=18,20", f"--restarts={restarts}")
        assert (code, out) == (2, "")
        assert err == "error: --restarts is passes of the search: 1 or more\n"


def test_more_factors_than_the_search_can_hold_is_a_clear_error() -> None:
    code, out, err = cli(*(f"f{i}=1,2" for i in range(sys.getrecursionlimit() + 100)))
    assert (code, out) == (2, "")
    assert err == "error: too many factors for the search, split the spec\n"


def test_an_empty_level_is_refused_and_a_trailing_comma_is_not() -> None:
    for spec in ("opt=,x,y", "opt=x,,y", "opt=x,y,,", "opt= ,x", "opt=,"):
        try:
            parse_spec([spec, "b=1,2"])
        except ValueError as error:
            assert str(error).startswith("opt has an empty level: "), spec
            continue
        raise AssertionError(f"accepted {spec}")
    assert parse_spec(["opt=x,y,", "b=1,2"])["opt"] == ["x", "y"]


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"{name}: ok")
