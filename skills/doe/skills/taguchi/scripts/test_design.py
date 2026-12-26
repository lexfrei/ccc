"""Runnable with pytest or directly: python3 test_design.py"""

from __future__ import annotations

import json
import os
import re
from itertools import combinations
from typing import Final

from arrays import TABLES, imbalance, parse, verified
from design import COVARIATE_PREFIX, assign, build, cell, parse_spec, select
from run_cli import run_cli

SKILL: Final = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "SKILL.md")


def test_arrays_are_pairwise_balanced() -> None:
    for name, rows in TABLES.items():
        assert imbalance(rows) == [], name


def test_skill_tables_match_the_arrays() -> None:
    """The prompt shows the arrays; the script uses them. They must not drift."""
    with open(SKILL) as handle:
        text = handle.read()
    blocks = re.findall(r"### (L\d+).*?```text\n(.*?)```", text, re.S)
    assert {name for name, _ in blocks} == set(TABLES)
    for name, body in blocks:
        rows = parse("\n".join(line.split(maxsplit=1)[1] for line in body.strip().splitlines()[1:]))
        assert rows == TABLES[name], name


def test_array_selection_takes_the_smallest_that_fits() -> None:
    cases = {
        "L4": {f"f{i}": ["a", "b"] for i in range(3)},
        "L8": {f"f{i}": ["a", "b"] for i in range(5)},
        "L9": {f"f{i}": ["a", "b", "c"] for i in range(4)},
        "L12": {f"f{i}": ["a", "b"] for i in range(11)},
        "L18": dict({f"f{i}": ["a", "b", "c"] for i in range(7)}, flag=["on", "off"]),
    }
    for expected, factors in cases.items():
        assert select(factors)[0] == expected


def test_mixed_levels_land_in_one_array() -> None:
    factors = {"gc": ["on", "off"], "pool": ["8", "16", "32"], "batch": ["1", "10", "100"]}
    name, placement = select(factors)
    assert name == "L9"
    runs = build(factors, name, placement)
    assert len(runs) == 9
    for factor, levels in factors.items():
        assert {run[factor] for run in runs} == set(levels)


def test_dummy_treatment_repeats_the_first_level() -> None:
    factors = {"gc": ["on", "off"], "pool": ["8", "16", "32"], "batch": ["1", "10", "100"]}
    name, placement = select(factors)
    assert placement["gc"][1] is True
    runs = build(factors, name, placement)
    counts = {level: sum(1 for r in runs if r["gc"] == level) for level in factors["gc"]}
    assert counts == {"on": 6, "off": 3}


def test_every_factor_pair_is_covered() -> None:
    factors = {f"f{i}": ["a", "b"] for i in range(7)}
    name, placement = select(factors)
    runs = build(factors, name, placement)
    for a, b in combinations(factors, 2):
        seen = {(run[a], run[b]) for run in runs}
        assert len(seen) == 4, (a, b, seen)


def test_columns_are_never_shared() -> None:
    factors = dict({f"f{i}": ["a", "b", "c"] for i in range(7)}, flag=["on", "off"])
    placement = assign(factors, "L18")
    assert placement is not None
    columns = [column for column, _ in placement.values()]
    assert len(columns) == len(set(columns))


def test_rejected_specs() -> None:
    for bad in (
        ["a=1,2,3,4", "b=1,2", "c=1,2"],
        ["a=1,2", "b=1,2"],
        ["a=1", "b=1,2", "c=1,2"],
        ["a=1,2", "a=3,4", "c=1,2"],
    ):
        try:
            parse_spec(bad)
        except ValueError:
            continue
        raise AssertionError(f"accepted invalid spec: {bad}")


def test_too_many_factors_is_refused() -> None:
    factors = {f"f{i}": ["a", "b"] for i in range(12)}
    try:
        select(factors)
    except ValueError:
        return
    raise AssertionError("accepted 12 two-level factors")


def test_forced_array_too_small_names_the_array() -> None:
    factors = {f"f{i}": ["a", "b"] for i in range(4)}
    try:
        select(factors, "L4")
    except ValueError as error:
        assert "L4" in str(error)
        return
    raise AssertionError("L4 accepted 4 factors")


def test_factor_named_like_a_covariate_is_refused() -> None:
    """analyze.py reads the prefix as a covariate, so the name has to be free."""
    try:
        parse_spec([f"{COVARIATE_PREFIX}mode=a,b", "b=1,2", "c=1,2"])
    except ValueError as error:
        assert COVARIATE_PREFIX in str(error)
        return
    raise AssertionError(f"accepted a factor named {COVARIATE_PREFIX}mode")


def test_a_corrupted_table_does_not_load() -> None:
    try:
        verified({"BAD": "1 1\n1 2\n2 1\n2 1"})
    except AssertionError as error:
        assert "BAD is not pairwise balanced" in str(error)
        return
    raise AssertionError("loaded an unbalanced table")


def test_an_unknown_array_is_refused() -> None:
    try:
        select({"a": ["1", "2"]}, "L5")
    except ValueError as error:
        assert "unknown array: L5" in str(error)
        return
    raise AssertionError("selected an array that does not exist")


def test_cli_prints_the_sheet() -> None:
    code, out, err = run_cli("design.py", "os=u|x,mac", "node=18,20", "lock=old,new")
    assert (code, err) == (0, "")
    assert out == (
        "**L4** — 4 runs (full factorial: 8), columns os=A, node=B, lock=C\n"
        "\n"
        "| Run | os | node | lock | Result |\n"
        "| --- | --- | --- | --- | --- |\n"
        "| 1 | u\\|x | 18 | old | |\n"
        "| 2 | u\\|x | 20 | new | |\n"
        "| 3 | mac | 18 | new | |\n"
        "| 4 | mac | 20 | old | |\n"
        "\n"
        "Only 2.0x cheaper than the full factorial (8 runs). If a run is not genuinely "
        "expensive, run the factorial instead and read the interactions directly.\n"
    )


def test_cli_names_the_dummy_treated_factors() -> None:
    spec = ["gc=on,off", "pool=8,16,32", "batch=1,10,100", "kind=a,b,c"]
    code, out, _ = run_cli("design.py", *spec)
    assert code == 0
    assert "Dummy-treated (2 levels in a 3-level column, first level repeated): gc." in out
    assert "cheaper than the full factorial" not in out
    code, out, _ = run_cli("design.py", *spec, "--json")
    sheet = json.loads(out)
    assert code == 0
    assert sheet["array"] == "L9"
    assert sheet["dummy_treated"] == ["gc"]
    assert sheet["runs"][0] == {"gc": "on", "pool": "8", "batch": "1", "kind": "a"}


def test_cli_reports_a_bad_spec() -> None:
    code, out, err = run_cli("design.py", "a=1,1", "b=1,2", "c=1,2")
    assert (code, out) == (2, "")
    assert err == "error: duplicate level in factor: 'a=1,1'\n"


def test_line_breaks_in_levels_do_not_break_the_table() -> None:
    assert cell("two\nlines|x") == "two lines\\|x"


def test_a_factor_named_like_a_column_of_the_results_is_refused() -> None:
    for name in ("run", "Run", "result", "RESULT", "result_1", "result2"):
        try:
            parse_spec([f"{name}=a,b", "b=1,2", "c=1,2"])
        except ValueError as error:
            assert str(error).startswith(f"{name}: ")
            continue
        raise AssertionError(f"accepted a factor named {name}")
    free = ["runner=a,b", "result_type=1,2", "time_limit=1,2", "y=1,2", "value=1,2"]
    assert len(parse_spec(free)) == 5


def test_an_empty_level_is_refused_and_a_trailing_comma_is_not() -> None:
    for spec in ("opt=,x,y", "opt=x,,y", "opt=x,y,,", "opt= ,x", "opt=,"):
        try:
            parse_spec([spec, "b=1,2", "c=1,2"])
        except ValueError as error:
            assert str(error).startswith("opt has an empty level: "), spec
            continue
        raise AssertionError(f"accepted {spec}")
    assert parse_spec(["opt=x,y,", "b=1,2", "c=1,2"])["opt"] == ["x", "y"]


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"{name}: ok")
