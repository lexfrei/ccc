"""Runnable with pytest or directly: python3 test_design.py"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable
from fractions import Fraction
from functools import cache
from itertools import combinations, product
from typing import Final

from arrays import TABLES, imbalance, levels_per_column, parse, verified
from design import (
    CANDIDATES,
    COVARIATE_PREFIX,
    Confounding,
    Placement,
    Slot,
    assign,
    build,
    cell,
    confounding,
    parse_spec,
    select,
)
from run_cli import run_cli

Score = tuple[int, Fraction]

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
        "Confounded in this sheet:\n"
        "\n"
        "- the effect of os cannot be told apart from the interaction of node and lock\n"
        "- the effect of node cannot be told apart from the interaction of os and lock\n"
        "- the effect of lock cannot be told apart from the interaction of os and node\n"
        "\n"
        "If such a factor stands out, the interaction may be the cause. To tell them apart, "
        "use `--array L8` (8 runs) or drop a factor you can rule out.\n"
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


# (2-level factors, 3-level factors): the array and its columns, 3-level factors first.
CHOSEN: Final = {
    (3, 0): ("L4", "ABC"),
    (4, 0): ("L8", "ABDG"),
    (5, 0): ("L8", "ABCDE"),
    (6, 0): ("L8", "ABCDEF"),
    (7, 0): ("L8", "ABCDEFG"),
    (8, 0): ("L12", "ABCDEFGH"),
    (9, 0): ("L12", "ABCDEFGHI"),
    (10, 0): ("L12", "ABCDEFGHIJ"),
    (11, 0): ("L12", "ABCDEFGHIJK"),
    (2, 1): ("L9", "ABC"),
    (3, 1): ("L9", "BACD"),
    (4, 1): ("L18", "FABCG"),
    (5, 1): ("L18", "FABCEG"),
    (6, 1): ("L18", "BACDEFG"),
    (7, 1): ("L18", "BACDEFGH"),
    (1, 2): ("L9", "ABC"),
    (2, 2): ("L9", "ABCD"),
    (3, 2): ("L18", "BHADE"),
    (4, 2): ("L18", "CFABEG"),
    (5, 2): ("L18", "CFABDEG"),
    (6, 2): ("L18", "BCADEFGH"),
    (0, 3): ("L9", "ABC"),
    (1, 3): ("L9", "ABCD"),
    (2, 3): ("L18", "BDHAC"),
    (3, 3): ("L18", "BCFAEG"),
    (4, 3): ("L18", "BCFADEG"),
    (5, 3): ("L18", "BCFADEGH"),
    (0, 4): ("L9", "ABCD"),
    (1, 4): ("L18", "BCFGA"),
    (2, 4): ("L18", "BCFGAD"),
    (3, 4): ("L18", "BCFGADE"),
    (4, 4): ("L18", "BCFGADEH"),
    (0, 5): ("L18", "CDEFG"),
    (1, 5): ("L18", "BCDFGA"),
    (2, 5): ("L18", "CDEFGAH"),
    (3, 5): ("L18", "BCFGHADE"),
    (0, 6): ("L18", "CDEFGH"),
    (1, 6): ("L18", "CDEFGHA"),
    (2, 6): ("L18", "BCDEFGAH"),
    (0, 7): ("L18", "BCDEFGH"),
    (1, 7): ("L18", "BCDEFGHA"),
}
# The mixes where the leftmost columns are not the best ones.
MOVED: Final = {
    *((4, 0), (3, 1), (4, 1), (5, 1), (3, 2), (4, 2), (5, 2), (2, 3), (3, 3), (4, 3), (5, 3)),
    *((1, 4), (2, 4), (3, 4), (4, 4), (0, 5), (1, 5), (2, 5), (3, 5), (0, 6), (1, 6)),
}


def mix(two: int, three: int) -> dict[str, list[str]]:
    factors = {f"t{i}": ["1", "2", "3"] for i in range(three)}
    return {**factors, **{f"b{i}": ["1", "2"] for i in range(two)}}


def letters(placement: Placement) -> str:
    return "".join(chr(ord("A") + slot.column) for slot in placement.values())


def test_the_chosen_columns_are_pinned() -> None:
    for (two, three), expected in CHOSEN.items():
        array, placement = select(mix(two, three))
        assert (array, letters(placement)) == expected, (two, three)
    mixes = {(two, three) for two in range(13) for three in range(9) if two + three >= 3}
    assert {m for m in mixes if any(assign(mix(*m), name) for name in CANDIDATES)} == set(CHOSEN)


def by_hand(columns: list[list[int]]) -> tuple[int, Fraction]:
    """Whether two of three columns settle another, and A3 over every possible combination."""
    n = len(columns[0])
    rows = [tuple(column[i] for column in columns) for i in range(n)]
    chi_square = Fraction(0)
    for combination in product(*(sorted(set(column)) for column in columns)):
        even = Fraction(n)
        for i, level in enumerate(combination):
            even *= Fraction(columns[i].count(level), n)
        chi_square += (rows.count(combination) - even) ** 2 / even
    settled = 0
    for third in range(3):
        seen: dict[tuple[int, ...], set[int]] = {}
        for row in rows:
            seen.setdefault(row[:third] + row[third + 1 :], set()).add(row[third])
        settled = max(settled, int(all(len(levels) == 1 for levels in seen.values())))
    return settled, chi_square / n


@cache
def score(array: str, slots: tuple[tuple[int, bool], ...]) -> tuple[int, Fraction]:
    """Settled groups and A3 of a set of (column, dummy-treated) slots, by brute force."""
    if len(slots) == 3:
        return by_hand([[1 if d and r[c] == 3 else r[c] for r in TABLES[array]] for c, d in slots])
    parts = [score(array, group) for group in combinations(slots, 3)]
    return sum(full for full, _ in parts), sum((a3 for _, a3 in parts), Fraction(0))


def test_no_other_columns_would_be_confounded_less() -> None:
    """Every set of columns for every mix, scored without the code under test."""
    for (two, three), (array, chosen) in CHOSEN.items():
        levels = levels_per_column(TABLES[array])
        halves = [i for i, count in enumerate(levels) if count == 2]
        thirds = [i for i, count in enumerate(levels) if count == 3]
        real = min(two, len(halves))

        def scored(whole: Iterable[int], dummies: Iterable[int], name: str = array) -> Score:
            slots = [*((c, False) for c in whole), *((c, True) for c in dummies)]
            return score(name, tuple(sorted(slots)))

        best = min(
            scored(whole + pairs, dummies)
            for whole in combinations(thirds, three)
            for dummies in combinations([c for c in thirds if c not in whole], two - real)
            for pairs in combinations(halves, real)
        )
        columns = [ord(letter) - ord("A") for letter in chosen]
        assert scored(columns[: three + real], columns[three + real :]) == best, (two, three)
        leftmost = scored(thirds[:three] + halves[:real], thirds[three : three + two - real])
        assert (leftmost != best) == ((two, three) in MOVED), (two, three)


def test_four_two_level_factors_are_free_of_each_others_interactions() -> None:
    # L8 with levels 1, 2 as +1, -1: column C is the product of A and B, so the
    # interaction of the first two factors is the same column as the third.
    signs = [[1 if level == 1 else -1 for level in row] for row in TABLES["L8"]]
    assert all(row[2] == row[0] * row[1] for row in signs)
    # Among A, B, D and G the product of any two agrees with a third in half of the runs.
    for i, j, k in combinations((0, 1, 3, 6), 3):
        assert sum(row[i] * row[j] == row[k] for row in signs) == 4
    factors = mix(4, 0)
    assert confounding(build(factors, *select(factors))) == Confounding([], 0, Fraction(0))
    leftmost = {name: Slot(i, dummy=False) for i, name in enumerate(factors)}
    found = confounding(build(factors, "L8", leftmost))
    assert [group.members for group in found.full] == [("b0", "b1", "b2")]
    assert found.a3 == 1


def test_a_tie_keeps_the_leftmost_columns() -> None:
    # A to E of an L8 hold two settled groups, ABC and ADE; so do other sets of five.
    assert score("L8", tuple((c, False) for c in range(5))) == (2, Fraction(2))
    assert score("L8", tuple((c, False) for c in range(2, 7))) == (2, Fraction(2))
    array, placement = select(mix(5, 0))
    assert (array, letters(placement)) == ("L8", "ABCDE")


def sheet(*argv: str) -> str:
    code, out, err = run_cli("design.py", *argv)
    assert (code, err) == (0, "")
    return out


def test_every_confounded_effect_is_named_in_json() -> None:
    data = json.loads(sheet("os=u,m", "node=18,20", "cache=w,c", "--json"))
    assert data["confounded"] == {
        "os": [["node", "cache"]],
        "node": [["os", "cache"]],
        "cache": [["os", "node"]],
    }


def test_two_interactions_on_one_factor_are_both_named() -> None:
    out = sheet("a=1,2", "b=1,2", "c=1,2", "d=1,2", "e=1,2")
    shown = (
        "- the effect of a cannot be told apart from the interaction of b and c, or of d and e\n"
    )
    assert shown in out
    assert "use `--array L12` (12 runs) or drop a factor you can rule out." in out


def test_a_sheet_no_array_can_untangle_says_so() -> None:
    out = sheet(*(f"f{i}=1,2,3" for i in range(7)))
    assert "No larger array here tells them apart: drop a factor you can rule out." in out
    assert "Partly confounded groups of three factors: 34." in out


def test_a_sheet_with_nothing_confounded_has_no_note() -> None:
    argv = ("a=1,2", "b=1,2", "c=1,2", "d=1,2")
    assert "onfounded" not in sheet(*argv)
    assert json.loads(sheet(*argv, "--json"))["confounded"] == {}


def test_a_partly_confounded_sheet_has_one_line_about_it() -> None:
    out = sheet(*(f"f{i}=1,2" for i in range(8)))
    assert "Partly confounded groups of three factors: 56." in out
    assert "cannot be told apart" not in out


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"{name}: ok")
