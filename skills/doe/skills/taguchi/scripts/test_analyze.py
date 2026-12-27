"""Runnable with pytest or directly: python3 test_analyze.py"""

from __future__ import annotations

import locale
import math
import os
import random
import re
import tempfile
from collections.abc import Sequence
from fractions import Fraction
from itertools import permutations, product
from typing import Final
from unittest import mock

from analyze import (
    Row,
    analyze,
    classify,
    descending,
    false_split_odds,
    level_means,
    permutation_p,
    read_outcomes,
    read_rows,
    signal_to_noise,
    smallest_p,
)
from arrays import TABLES
from run_cli import Result, run_cli

L4: Final[list[Row]] = [
    {"os": "ubuntu", "node": "18", "lockfile": "frozen"},
    {"os": "ubuntu", "node": "20", "lockfile": "fresh"},
    {"os": "macos", "node": "18", "lockfile": "fresh"},
    {"os": "macos", "node": "20", "lockfile": "frozen"},
]
FACTORS: Final = ["os", "node", "lockfile"]


def rows_with(results: list[str]) -> list[Row]:
    return [{**row, "result": results[i]} for i, row in enumerate(L4)]


def test_signal_to_noise_matches_the_definitions() -> None:
    assert math.isclose(signal_to_noise([2, 4], "minimize"), -10.0, abs_tol=1e-9)
    assert math.isclose(
        signal_to_noise([2, 4], "maximize"), -10 * math.log10(0.15625), abs_tol=1e-9
    )
    assert math.isclose(signal_to_noise([10, 12], "target"), 10 * math.log10(121 / 2), abs_tol=1e-9)


def test_target_needs_repeats() -> None:
    for values, goal in (([5], "target"), ([7, 7], "target"), ([0, 1], "maximize")):
        try:
            signal_to_noise(values, goal)
        except ValueError:
            continue
        raise AssertionError(f"accepted {goal} on {values}")


def test_outcomes_read_words_and_numbers() -> None:
    assert read_outcomes({"result": "fail"}, ["result"]) == [1.0]
    assert read_outcomes({"result": "PASS"}, ["result"]) == [0.0]
    assert read_outcomes({"y1": "1.5", "y2": "2"}, ["y1", "y2"]) == [1.5, 2.0]
    assert read_outcomes({"result": ""}, ["result"]) is None
    try:
        read_outcomes({"result": "maybe"}, ["result"])
    except ValueError:
        return
    raise AssertionError("accepted a non-numeric, non-binary outcome")


def test_numeric_levels_stay_in_numeric_order() -> None:
    rows = [{"pool": v} for v in ("32", "8", "16")]
    assert list(level_means(rows, "pool", [1.0, 2.0, 3.0])) == ["8", "16", "32"]


def test_clean_split_is_reported_with_its_odds() -> None:
    report = analyze(
        rows_with(["pass", "pass", "fail", "fail"]), FACTORS, ["result"], [], None, None
    )
    assert "os=macos" in report
    # In an L4 with two failures some factor always splits cleanly.
    odds = false_split_odds(L4, FACTORS, 2)
    assert odds is not None
    assert math.isclose(odds, 1.0, abs_tol=1e-9)


def test_all_pass_and_all_fail_are_called_out() -> None:
    assert "Nothing failed anywhere" in analyze(
        rows_with(["pass"] * 4), FACTORS, ["result"], [], None, None
    )
    assert "Everything failed" in analyze(
        rows_with(["fail"] * 4), FACTORS, ["result"], [], None, None
    )


def test_unfinished_array_is_refused() -> None:
    rows = rows_with(["fail", "pass", "", "pass"])
    try:
        analyze(rows, FACTORS, ["result"], [], None, None)
    except ValueError:
        return
    raise AssertionError("analyzed an array with a missing outcome")


def test_permutation_p_is_deterministic_and_ordered() -> None:
    scores = [0.0, 0.0, 1.0, 1.0]
    strong = permutation_p(L4, "os", scores, 0)
    weak = permutation_p(L4, "node", scores, 0)
    assert strong == permutation_p(L4, "os", scores, 0)
    assert strong < weak
    assert weak == 1.0


def test_classify_finds_outcomes_and_keeps_factors() -> None:
    columns = ["run", "os", "node", "y1", "y2", "region"]
    factors, outcomes, covariates = classify(columns, [], ["region"])
    assert factors == ["os", "node"]
    assert outcomes == ["y1", "y2"]
    assert covariates == ["region"]
    try:
        classify(["run", "os", "node"], [], [])
    except ValueError:
        return
    raise AssertionError("classified a CSV with no outcome column")


def test_covariate_tracking_the_outcome_is_flagged() -> None:
    rows = [
        {**row, "region": "eu" if row["os"] == "ubuntu" else "us"}
        for row in rows_with(["pass", "pass", "fail", "fail"])
    ]
    report = analyze(rows, FACTORS, ["result"], ["region"], None, None)
    assert "Covariate `region`" in report
    assert "hole in the balance" in report


L9_ROWS: Final[list[Row]] = [{"a": a, "b": b} for a in ("1", "2", "3") for b in ("1", "2", "3")]


def test_censored_runs_are_reported_and_ranked() -> None:
    rows = [dict(row, result="fail" if row["a"] == "3" else "10") for row in L9_ROWS]
    report = analyze(rows, ["a", "b"], ["result"], [], "minimize", None)
    assert "3 of 9 runs produced no measurement" in report
    assert "Ranked by how strongly a level predicts failure: a" in report
    # The survivors still get a main-effects pass, flagged as unbalanced.
    assert "no longer a balanced array" in report
    assert "S/N ratio per run" in report


def test_mostly_censored_array_stops_before_the_means() -> None:
    rows = [dict(row, result="12" if row == L9_ROWS[0] else "fail") for row in L9_ROWS]
    report = analyze(rows, ["a", "b"], ["result"], [], "minimize", None)
    assert "Too few rows measured anything" in report
    assert "S/N ratio per run" not in report


def test_pass_fail_only_array_stays_binary() -> None:
    rows = [dict(row, result="fail" if row["a"] == "1" else "pass") for row in L9_ROWS]
    report = analyze(rows, ["a", "b"], ["result"], [], None, None)
    assert "Binary outcome: 3 of 9 runs failed" in report
    assert "produced no measurement" not in report


def test_zero_one_reads_the_same_as_pass_fail() -> None:
    """The same experiment written twice has to accuse the same level."""
    words = analyze(
        rows_with(["pass", "pass", "fail", "fail"]), FACTORS, ["result"], [], None, None
    )
    digits = analyze(rows_with(["1", "1", "0", "0"]), FACTORS, ["result"], [], None, None)
    assert "os=macos" in words
    assert words == digits


def test_binary_outcome_gets_no_optimum_from_a_goal() -> None:
    report = analyze(
        rows_with(["pass", "pass", "fail", "fail"]),
        FACTORS,
        ["result"],
        [],
        "minimize",
        None,
    )
    assert "Predicted optimum" not in report
    assert "os=macos" in report
    assert "accusation run" in report
    everything = analyze(rows_with(["fail"] * 4), FACTORS, ["result"], [], "minimize", None)
    assert "Everything failed" in everything
    assert "Predicted optimum" not in everything


# `a` moves the mean and nothing else: its spread scales with its own level, so
# every run has the same S/N and only `b` ranks on stability. That is the sheet
# the two-step exists for — the S/N table cannot tell the three `a` levels apart.
TARGET_SHEET: Final[list[Row]] = [
    {
        "a": a,
        "b": b,
        "y1": f"{float(a) * (1 - k):g}",
        "y2": f"{float(a) * (1 + k):g}",
    }
    for a in ("100", "200", "300")
    for b, k in (("tight", 0.001), ("loose", 0.01), ("wild", 0.05))
]


def test_target_goal_steers_onto_the_target() -> None:
    low = analyze(TARGET_SHEET, ["a", "b"], ["y1", "y2"], [], "target", 100.0)
    high = analyze(TARGET_SHEET, ["a", "b"], ["y1", "y2"], [], "target", 300.0)
    assert "Two-step answer for target=100" in low
    assert "Predicted optimum: a=100" in low
    assert "Predicted optimum: a=300" in high
    # Step one is the stability factor, step two the knob that is flat on S/N.
    assert "1. Stability: b=tight" in low
    assert "2. Steering: a=100" in low
    assert "predicted mean 100 against a target of 100" in low


def test_target_outside_the_measured_range_is_flagged() -> None:
    report = analyze(TARGET_SHEET, ["a", "b"], ["y1", "y2"], [], "target", 900.0)
    assert "outside the range this array measured" in report


def test_target_without_a_value_is_refused() -> None:
    try:
        analyze(TARGET_SHEET, ["a", "b"], ["y1", "y2"], [], "target", None)
    except ValueError:
        return
    raise AssertionError("analyzed a target sheet with no target to steer onto")


def test_table_widens_for_a_four_level_factor() -> None:
    rows = [
        {"pool": pool, "gc": gc, "result": result}
        for pool, gc, result in (
            ("1", "a", "10"),
            ("2", "b", "20"),
            ("3", "a", "30"),
            ("4", "b", "40"),
        )
    ]
    report = analyze(rows, ["pool", "gc"], ["result"], [], None, None)
    table = [line for line in report.splitlines() if line.startswith("| ")]
    assert "level 4" in table[0]
    assert len({line.count("|") for line in table}) == 1


def test_pipes_in_levels_do_not_break_the_table() -> None:
    rows = [
        {"filter": "a|b", "result": "10"},
        {"filter": "c", "result": "20"},
    ]
    assert r"a\|b" in analyze(rows, ["filter"], ["result"], [], None, None)


def test_large_means_print_as_numbers_not_exponents() -> None:
    """1002 ms is a lap time; 1e+03 is a number nobody can act on."""
    rows = [
        {"pool": pool, "batch": str(i), "y1": str(base), "y2": str(base + 4)}
        for pool, base in (("8", 200.0), ("16", 1000.0))
        for i in (0, 1)
    ]
    report = analyze(rows, ["pool", "batch"], ["y1", "y2"], [], "target", 1000.0)
    assert "predicted mean 1002" in report
    assert "1e+03" not in report


def test_outcome_type_forces_a_numeric_zero_one_column() -> None:
    """An error count of 0 is the good run; as pass/fail the 0 is the failure."""
    rows = [
        {"pool": pool, "batch": str(i), "result": errors}
        for pool, errors in (("8", "0"), ("16", "1"))
        for i in (0, 1)
    ]
    factors = ["pool", "batch"]
    auto = analyze(rows, factors, ["result"], [], None, None)
    assert "every failure sits at **pool=8**" in auto
    numeric = analyze(rows, factors, ["result"], [], None, None, "numeric")
    assert "Binary outcome" not in numeric
    assert "pool | 8: 0" in numeric


def test_table_means_are_not_exponents() -> None:
    """The complaint is about the table, which is where the means are read."""
    rows = [
        {"pool": pool, "batch": str(i), "result": str(rss)}
        for pool, rss in (("8", 134217728), ("16", 268435456))
        for i in (0, 1)
    ]
    report = analyze(rows, ["pool", "batch"], ["result"], [], None, None)
    assert "134217728" in report
    assert "e+0" not in report


def report_on(text: str, *argv: str) -> Result:
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, "results.csv")
        with open(path, "w") as handle:
            handle.write(text)
        return run_cli("analyze.py", path, *argv)


def refusal(text: str, *argv: str) -> str:
    code, out, err = report_on(text, *argv)
    assert (code, out) == (2, ""), out
    return err


def test_cli_prints_the_report() -> None:
    code, out, err = report_on("run,os,result\n1,a,10\n2,a,12\n3,b,20\n4,b,22\n")
    assert (code, err) == (0, "")
    assert "| os | a: 11 | b: 21 | 10 | 0.346 |" in out
    assert "Ranked by effect size: os." in out
    assert "No repeats recorded" in out


def test_cli_ranks_on_the_goal() -> None:
    text = "os,y1,y2\na,10,12\na,10,12\nb,20,22\nb,20,22\n"
    code, out, _ = report_on(text, "--goal", "minimize")
    assert code == 0
    assert "Noise floor: mean spread between repeats of the same run is 2." in out
    assert "Predicted optimum: os=a." in out
    code, out, _ = report_on(text, "--goal", "target=21")
    assert code == 0
    assert "Two-step answer for target=21" in out


def test_cli_refuses_what_it_cannot_read() -> None:
    sheet = "os,result\na,1\nb,2\n"
    assert "no data rows" in refusal("os,result\n")
    assert "column not in the CSV: nope" in refusal(sheet, "--outcome", "nope")
    assert "no factor columns left" in refusal("run,result\n1,2\n")
    assert "unknown goal: fastest" in refusal(sheet, "--goal", "fastest")
    assert "pass --goal target=VALUE (got 'target')" in refusal(sheet, "--goal", "target")
    assert "'2' is neither a number nor pass/fail" in refusal(sheet, "--outcome-type", "binary")
    assert "'maybe' is neither a number nor pass/fail" in refusal("os,result\na,maybe\nb,2\n")


def test_unknown_goal_has_no_ratio() -> None:
    try:
        signal_to_noise([1.0, 2.0], "fastest")
    except ValueError as error:
        assert "unknown goal: fastest" in str(error)
        return
    raise AssertionError("scored a goal that does not exist")


def test_split_odds_need_a_mixed_outcome_and_a_varying_factor() -> None:
    assert false_split_odds(L4, FACTORS, 0) is None
    assert false_split_odds(L4, FACTORS, 4) is None
    constant = [{**row, "arch": "arm"} for row in L4]
    assert false_split_odds(constant, [*FACTORS, "arch"], 2) == false_split_odds(L4, FACTORS, 2)


def test_likely_coincidence_is_worded_as_a_lead() -> None:
    lead = analyze(rows_with(["pass", "pass", "fail", "fail"]), FACTORS, ["result"], [], None, None)
    assert "treat the split as a lead" in lead
    # All six failures in one of two groups of six: 2 * C(6, 6) / C(12, 6), about 0.002.
    rows = [{"a": "12"[i // 6], "result": "pass" if i < 6 else "fail"} for i in range(12)]
    solid = analyze(rows, ["a"], ["result"], [], None, None)
    assert "A coincidence at that rate is unlikely" in solid


def test_extreme_means_keep_the_exponent() -> None:
    rows = [{"os": level, "result": value} for level, value in (("a", "2e13"), ("b", "0.00001"))]
    report = analyze(rows, ["os"], ["result"], [], None, None)
    assert "a: 2e+13" in report
    assert "b: 1e-05" in report


def test_innocent_covariate_is_only_reported() -> None:
    rows = [
        {**row, "cov_t": "xyyx"[i], "result": ("10", "11", "20", "21")[i]}
        for i, row in enumerate(L4)
    ]
    report = analyze(rows, FACTORS, ["result"], ["cov_t"], None, None)
    assert "Covariate `cov_t`: x=15.5, y=15.5 (spread 0)." in report
    assert "hole in the balance" not in report


def stability_sheet() -> list[Row]:
    """One knob, eight runs around 100, and the loose level spreads wider."""
    return [
        {"seal": seal, "y1": str(100 - gap), "y2": str(100 + gap)}
        for seal, gaps in (("tight", (1, 1.1, 1.2, 1.3)), ("loose", (5, 5.1, 5.2, 5.3)))
        for gap in gaps
    ]


def test_nothing_steers_when_every_factor_moves_stability() -> None:
    rows = stability_sheet()
    report = analyze(rows, ["seal"], ["y1", "y2"], [], "target", 100.0)
    assert "1. Stability: seal=tight" in report
    assert "2. Steering: no knob left" in report
    assert "nothing steers the mean for free" in report


def test_no_knob_is_called_free_when_all_of_them_matter() -> None:
    report = analyze(stability_sheet(), ["seal"], ["y1", "y2"], [], "minimize", None)
    assert "Predicted optimum: seal=tight." in report
    assert "Indistinguishable from noise" not in report


def test_steering_search_is_capped() -> None:
    knobs = [f"k{i}" for i in range(9)]
    rows = [
        {
            **{knob: str((i * (j + 3) + j * j) % 5) for j, knob in enumerate(knobs)},
            "y1": str(100 + (i * 7) % 11),
            "y2": str(113 + (i * 5) % 13),
        }
        for i in range(25)
    ]
    report = analyze(rows, knobs, ["y1", "y2"], [], "target", 104.0)
    steering = next(line for line in report.splitlines() if line.startswith("2. Steering"))
    # Five levels a knob: six knobs are 15625 combinations, a seventh passes the cap.
    assert steering.count("=") == 6


def test_line_breaks_in_levels_do_not_break_the_table() -> None:
    rows = [{"os": "two\nlines", "result": "10"}, {"os": "c", "result": "20"}]
    assert "| os | two lines: 10 |" in analyze(rows, ["os"], ["result"], [], None, None)


def test_a_sheet_in_the_encoding_of_the_locale_is_read() -> None:
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, "results.csv")
        with open(path, "wb") as handle:
            handle.write("drink,result\n\u8336,10\n\u6c34,20\n".encode("gbk"))
        with mock.patch.object(locale, "getpreferredencoding", return_value="gbk"):
            assert [row["drink"] for row in read_rows(path)] == ["\u8336", "\u6c34"]
        with mock.patch.object(locale, "getpreferredencoding", return_value="utf-8"):
            code, _, err = run_cli("analyze.py", path)
        assert code == 2
        assert f"{path} is not readable as text: 'utf-8' codec" in err


def test_a_byte_order_mark_is_not_part_of_the_first_column() -> None:
    code, out, _ = report_on("\ufeffrun,os,result\n1,a,10\n2,b,20\n")
    assert code == 0
    # By hand: 20 - 10 = 10 for the only factor; the run number is not one.
    assert "| os | a: 10 | b: 20 | 10 |" in out
    assert "Ranked by effect size: os." in out


def test_a_csv_whose_columns_do_not_line_up_is_refused() -> None:
    assert "row 1 has a value outside the named columns: '2'" in refusal("os,result\na,1,2\nb,3\n")
    assert "outside the named columns: 'x'" in refusal("os,result,\na,1,x\nb,3,\n")
    assert "column named twice in the CSV: result" in refusal("os,result, result\na,1,5\nb,2,6\n")
    assert "not readable as CSV" in refusal(f"os,result\n{'a' * 140_000},1\nb,2\n")


def test_empty_trailing_columns_are_not_a_factor() -> None:
    code, out, _ = report_on("os,result,,\na,10,,\nb,20\n\n")
    assert code == 0
    assert "Ranked by effect size: os." in out


def test_only_the_documented_goals_are_accepted() -> None:
    sheet = "os,y1,y2\na,1,2\nb,3,4\n"
    for goal in ("targets=5", "targetfoo", "", "minimize=3"):
        assert f"unknown goal: {goal}\n" in refusal(sheet, "--goal", goal)
    for goal in ("target=nan", "target=inf", "target="):
        assert f"pass --goal target=VALUE (got '{goal}')" in refusal(sheet, "--goal", goal)


def test_an_outcome_that_measured_nothing_is_not_averaged() -> None:
    assert "outcome 'nan' is neither a number nor pass/fail" in refusal("os,y\na,nan\nb,2\n")
    assert "outcome 'inf' is not a finite number" in refusal("os,y\na,inf\nb,2\n")
    assert "outcome '1e999' is not a finite number" in refusal("os,y\na,1e999\nb,2\n")


def test_a_level_named_nan_does_not_scramble_the_order() -> None:
    rows = [{"mode": level} for level in ("nan", "8", "1")]
    assert list(level_means(rows, "mode", [1.0, 2.0, 3.0])) == ["nan", "8", "1"]


def test_an_undefined_ratio_says_why() -> None:
    for values, goal, reason in (
        ([0.0, 0.0], "minimize", "every outcome is zero"),
        ([-1.0, 1.0], "target", "mean is zero"),
        ([1e200, 1.0], "minimize", "too large or small"),
        ([1e-170, 1.0], "maximize", "too large or small"),
    ):
        try:
            signal_to_noise(values, goal)
        except ValueError as error:
            assert reason in str(error), (values, goal)
            continue
        raise AssertionError(f"scored {goal} on {values}")
    assert math.isclose(signal_to_noise([0.0, 2.0], "minimize"), -10 * math.log10(2))


def test_a_ratio_of_zero_has_no_sign() -> None:
    for goal in ("minimize", "maximize"):
        assert math.copysign(1, signal_to_noise([1.0], goal)) == 1, goal


def test_surviving_runs_keep_their_numbers() -> None:
    rows = [{**row, "result": "fail" if i == 1 else str(10 + i)} for i, row in enumerate(L9_ROWS)]
    report = analyze(rows, ["a", "b"], ["result"], [], "minimize", None)
    assert "| 1 | 10 |" in report
    assert "| 3 | 12 |" in report
    assert "| 9 | 18 |" in report
    assert "| 2 | " not in report


def test_a_column_that_never_varies_is_not_accused() -> None:
    rows = [{**row, "arch": "arm"} for row in rows_with(["pass", "pass", "fail", "fail"])]
    report = analyze(rows, [*FACTORS, "arch"], ["result"], [], None, None)
    # By hand: one level holds both failures of four runs in 2 * C(2,2) / C(4,2) = 1/3
    # of the draws for each two-level factor, three of them make 1.00; the one level
    # of arch holds them in C(4,2) / C(4,2) = 1 of the draws, so it says nothing.
    assert "chance alone produces about 1.00 clean splits" in report
    assert "every failure sits at **os=macos**" in report
    assert "arch=arm" not in report


def test_p_does_not_depend_on_the_unit_of_the_outcome() -> None:
    """Checked against the exact test: p is the share of relabellings whose delta
    is at least the observed one, here over all C(4, 2) = 6 ways to pick two runs."""
    rows = [{"os": level} for level in "aabb"]
    outcomes = [0.1, 0.3, 0.4, 0.2]
    # |mean of a pair - mean of the rest| over the six pairs, by hand:
    # {.1,.3}=.1 {.1,.4}=0 {.1,.2}=.2 and the same three again for their
    # complements, so four of six reach the observed .1.
    exact = 4 / 6
    for unit in (1.0, 1e-13, 12345.678, 987654321.123):
        sheet = [{**row, "y": repr(outcomes[i] * unit)} for i, row in enumerate(rows)]
        cells = analyze(sheet, ["os"], ["y"], [], None, None).split("| os |")[1].splitlines()[0]
        p_value = float(cells.split("|")[-2])
        assert abs(p_value - exact) < 0.04, (unit, p_value)


def cancelling(first: str, second: str) -> list[dict[str, str]]:
    """An L8 whose factor `a` picks one of two sets of repeats."""
    rows = []
    for a, b, c in product("12", repeat=3):
        y1, y2, y3 = (first if a == "1" else second).split(",")
        d = "1" if (a + b + c).count("2") % 2 else "2"
        rows.append({"a": a, "b": b, "c": c, "d": d, "y1": y1, "y2": y2, "y3": y3})
    return rows


def test_scores_that_differ_by_rounding_alone_are_ties() -> None:
    # By hand: 0.1 + 0.2 - 0.3 = 0.3 - 0.2 - 0.1 = 0, so every run mean is 0. Repeats
    # 0, x, 2x have mean x and variance x^2, a ratio of 1 and 0 dB for any x. With all
    # runs alike every relabelling ties and p is 1.
    zero_means = cancelling("0.1,0.2,-0.3", "0.3,-0.2,-0.1")
    same_ratio = cancelling("0,0.1,0.2", "0,0.3,0.6")
    factors, outcomes = ["a", "b", "c", "d"], ["y1", "y2", "y3"]
    for rows, goal, target in ((zero_means, None, None), (same_ratio, "target", 1.0)):
        report = analyze(rows, factors, outcomes, [], goal, target)
        for factor in factors:
            line = next(x for x in report.splitlines() if x.startswith(f"| {factor} |"))
            assert line.endswith("| 1.000 |"), line
    assert "1. Stability: nothing" in report


def test_a_covariate_is_not_accused_of_a_rounding_error() -> None:
    # Every run mean is 0 by hand, so no level of the covariate differs from another.
    rows = [{**row, "cov_t": row["a"]} for row in cancelling("0.1,0.2,-0.3", "0.3,-0.2,-0.1")]
    report = analyze(rows, ["a", "b", "c", "d"], ["y1", "y2", "y3"], ["cov_t"], None, None)
    assert "Covariate `cov_t`" in report
    assert "hole in the balance" not in report


def test_half_of_the_largest_delta_accuses_a_covariate_in_any_unit() -> None:
    # By hand: a is 0.45 against 0.25, a delta of 0.2; cov_t is 0.4 against 0.3, half of it.
    for outcomes in (("0.5", "0.4", "0.3", "0.2"), ("5", "4", "3", "2")):
        rows = [{"a": "1122"[i], "cov_t": "1212"[i], "y": y} for i, y in enumerate(outcomes)]
        report = analyze(rows, ["a"], ["y"], ["cov_t"], None, None)
        assert "hole in the balance" in report, outcomes


def test_a_covariate_without_any_effect_is_not_accused() -> None:
    rows = [{**row, "cov_t": "xyyx"[i]} for i, row in enumerate(rows_with(["pass"] * 4))]
    report = analyze(rows, FACTORS, ["result"], ["cov_t"], None, None)
    # By hand: no run failed, so both failure rates are 0 / 2 and their spread is 0.
    assert "Covariate `cov_t`: x=0, y=0 (spread 0)." in report
    assert "hole in the balance" not in report


def test_a_doubled_outcome_is_not_put_below_the_noise_floor() -> None:
    # By hand: repeats spread by 10 and 20, so the floor is 15, in the unit of the
    # outcome. Doubling every outcome costs 20 * log10(2) = 6.02 dB in any unit.
    rows = [{"k": "one", "y1": "100", "y2": "110"}, {"k": "two", "y1": "200", "y2": "220"}]
    report = analyze(rows, ["k"], ["y1", "y2"], [], "minimize", None)
    assert "Noise floor: mean spread between repeats of the same run is 15." in report
    assert "| 6.0206 |" in report
    assert "separates nothing" not in report


def test_the_noise_floor_is_not_compared_with_decibels() -> None:
    comparable = analyze(TARGET_SHEET, ["a", "b"], ["y1", "y2"], [], None, None)
    assert "A delta below that separates nothing." in comparable
    decibels = analyze(TARGET_SHEET, ["a", "b"], ["y1", "y2"], [], "minimize", None)
    assert "A delta below that separates nothing." not in decibels
    assert "the deltas below are in dB, so judge them by p" in decibels


def test_a_column_named_twice_counts_once() -> None:
    # One measurement a run has no spread; read twice it had one, of 10 - 10 = 0.
    text = "os,result\na,10\nb,20\n"
    code, out, _ = report_on(text, "--outcome", "result", "--outcome", "result")
    assert code == 0
    assert "No repeats recorded" in out
    assert "Noise floor" not in out
    columns = ["os", "result", "region"]
    assert classify(columns, ["result", "result"], ["region", "region"]) == (
        ["os"],
        ["result"],
        ["region"],
    )


def test_the_journal_csv_needs_no_covariate_option() -> None:
    sheet = "run,os,result_1,cov_region\n1,a,10,eu\n2,b,20,us\n"
    code, out, _ = report_on(sheet)
    assert code == 0
    assert "Covariate `cov_region`" in out
    with open(os.path.join(os.path.dirname(__file__), "..", "SKILL.md")) as handle:
        assert "analyze.py results.csv --covariate region" not in handle.read()


def column(*sizes: int) -> list[Row]:
    """A sheet of one factor whose levels hold that many runs each."""
    return [{"k": f"level{i}"} for i, size in enumerate(sizes) for _ in range(size)]


def test_smallest_p_counts_the_relabellings_that_tie_with_the_clearest_split() -> None:
    # By hand: tying relabellings over n! / (n1! n2! ...).
    for sizes, expected in (
        ((2, 2), 2 / 6),
        ((4, 4), 2 / 70),
        ((3, 6), 1 / 84),
        ((3, 3, 3), 6 / 1680),
        ((1, 1, 2), 2 / 12),
        ((1, 1, 1, 1), 24 / 24),
        ((4,), 1.0),
    ):
        assert math.isclose(smallest_p(column(*sizes), "k"), expected), sizes


def test_smallest_p_is_what_the_exact_test_reaches() -> None:
    """Enumerates every relabelling of widely spaced outcomes instead of sampling them."""
    for sizes in ((2, 2), (1, 3), (2, 3), (1, 1, 2), (2, 2, 2), (1, 2, 3), (1, 1, 1, 2)):
        rows = column(*sizes)
        outcomes = [float(3**i) for i in range(len(rows))]
        deltas = []
        for order in permutations(outcomes):
            means = level_means(rows, "k", order).values()
            deltas.append(max(means) - min(means))
        clearest = max(deltas) * (1 - 1e-12)
        share = sum(delta >= clearest for delta in deltas) / len(deltas)
        assert math.isclose(smallest_p(rows, "k"), share), sizes


def test_a_small_array_does_not_call_a_strong_factor_free() -> None:
    text = "os,node,result\na,x,10\na,y,11\nb,x,90\nb,y,95\n"
    code, out, _ = report_on(text, "--goal", "minimize")
    assert code == 0
    assert "Predicted optimum: os=a, node=x." in out
    assert "Indistinguishable from noise" not in out
    assert "Too few runs to tell a real effect from noise for os, node" in out
    assert "in 4 runs the smallest p such a column can reach is 0.33" in out


def test_a_small_array_has_no_steering_knob() -> None:
    text = "os,node,y1,y2\na,x,10,12\na,y,11,13\nb,x,90,94\nb,y,95,97\n"
    code, out, _ = report_on(text, "--goal", "target=50")
    assert code == 0
    assert "2. Steering: undecided" in out
    assert "Too few runs to tell" in out
    assert "Every factor moves S/N" not in out


def test_a_factor_left_with_one_level_is_not_free_to_set() -> None:
    """Every run at A=2 failed, so the survivors hold A=1 alone."""
    rows = [
        {
            **{name: str(row[k]) for k, name in enumerate("abcd")},
            "y1": "fail" if row[0] == 2 else f"{9 + i}",
            "y2": f"{12 + i}",
        }
        for i, row in enumerate(TABLES["L8"])
    ]
    for goal, target in (("minimize", None), ("target", 11.0)):
        report = analyze(rows, ["a", "b", "c", "d"], ["y1", "y2"], [], goal, target)
        assert "Only one level was measured of a, so" in report
        assert "Too few runs to tell a real effect from noise for " in report
        assert "free to set by cost" not in report
        assert "2. Steering: a" not in report


def test_a_bound_on_the_cut_off_counts_as_too_small() -> None:
    # A level with 1 of 5 runs: 1 of 5 relabellings is as clear, so p is 0.2 at best,
    # and the sampled p of this clearest split came out as 0.202.
    assert smallest_p(column(1, 4), "k") == 0.2
    outcomes = ["1000", "1001", "10", "1002", "1003"]
    rows = [{"k": "hi" if y == "10" else "lo", "result": y} for y in outcomes]
    report = analyze(rows, ["k"], ["result"], [], "minimize", None)
    assert "Too few runs to tell a real effect from noise for k" in report
    assert "free to set by cost" not in report


def test_an_array_large_enough_still_names_the_free_factors() -> None:
    rows = [{**row, "result": "12"[row["a"] == "3"] + "0"} for row in L9_ROWS]
    report = analyze(rows, ["a", "b"], ["result"], [], "minimize", None)
    assert "free to set by cost or convenience: b." in report
    assert "Too few runs" not in report


def test_a_ratio_outside_its_domain_is_refused_with_advice() -> None:
    negative = "gain,result\nlo,-100\nlo,-90\nhi,10\nhi,12\n"
    for goal in ("minimize", "maximize"):
        err = refusal(negative, "--goal", goal)
        assert f"{goal} S/N is undefined for a negative outcome" in err
        assert "shift the scale, or use --goal target=VALUE" in err
    err = refusal("gain,result\nlo,0\nhi,10\n", "--goal", "maximize")
    assert "maximize S/N is undefined for a zero outcome" in err
    assert "shift the scale, or use --goal target=VALUE" in err


def test_a_rounding_error_is_not_scored_as_a_ratio() -> None:
    # By hand: equal repeats have variance 0, and 0.1 + 0.2 - 0.3 = 0. In binary the
    # sums are off in the last digit, which made about 315 dB of the first two and -320 of
    # the third.
    cases = (
        ([0.1, 0.1, 0.1], "zero variance"),
        ([12.3, 12.3, 12.3], "zero variance"),
        ([0.1, 0.2, -0.3], "mean is zero"),
    )
    for values, reason in cases:
        try:
            score = signal_to_noise(values, "target")
        except ValueError as error:
            assert reason in str(error)
        else:
            raise AssertionError(f"{values} scored {score}")


def test_a_stable_negative_outcome_is_scored_by_the_target_ratio() -> None:
    # Mean -100, variance ((-1)^2 + 1^2) / 1 = 2: 10 * log10(10000 / 2), as for +100.
    expected = 10 * math.log10(5000)
    assert math.isclose(signal_to_noise([-101.0, -99.0], "target"), expected)
    assert math.isclose(signal_to_noise([99.0, 101.0], "target"), expected)


def table_row(text: str, factor: str, *argv: str) -> str:
    code, out, err = report_on(text, *argv)
    assert code == 0, err
    return next(line for line in out.splitlines() if line.startswith(f"| {factor} |"))


def test_small_means_keep_four_significant_digits() -> None:
    # lo: (0.00012 + 0.00014) / 2 = 0.00013, hi: (0.00016 + 0.00024) / 2 = 0.0002.
    sheet = "k,n,result\nlo,x,0.00012\nlo,y,0.00014\nhi,x,0.00016\nhi,y,0.00024\n"
    assert table_row(sheet, "k").startswith("| k | lo: 0.00013 | hi: 0.0002 | 7e-05 |")
    # (0.0123456 + 0.0123458) / 2 = 0.0123457, and 0.5 + 1/3 keeps its four decimals.
    sheet = "k,result\nlo,0.0123456\nlo,0.0123458\nhi,0.5\nhi,0.1666666\n"
    assert table_row(sheet, "k").startswith("| k | lo: 0.01235 | hi: 0.3333 | 0.321 |")


def test_a_delta_that_is_only_rounding_prints_as_zero() -> None:
    # (0.1 + 0.7) / 2 and (0.3 + 0.5) / 2 are both 0.4 and differ by 5.55e-17 in floats.
    sheet = "k,n,result\nlo,x,0.1\nlo,y,0.7\nhi,x,0.3\nhi,y,0.5\n"
    assert table_row(sheet, "k").startswith("| k | lo: 0.4 | hi: 0.4 | 0 |")


def test_the_size_of_a_rounding_error_follows_the_repeats() -> None:
    # Every run mean is 0 and every ratio is 0 dB, see the test on ties.
    factors, outcomes = ["a", "b", "c", "d"], ["y1", "y2", "y3"]
    rows = [{**row, "cov_t": row["a"]} for row in cancelling("0.1,0.2,-0.3", "0.3,-0.2,-0.1")]
    report = analyze(rows, factors, outcomes, ["cov_t"], None, None)
    assert "| 0 | 1.000 |" in next(x for x in report.splitlines() if x.startswith("| a |"))
    assert "(spread 0)" in report
    rows = cancelling("0,0.1,0.2", "0,0.3,0.6")
    report = analyze(rows, factors, outcomes, [], "target", 1.0)
    assert "| 0 | 1.000 |" in next(x for x in report.splitlines() if x.startswith("| a |"))


def test_a_predicted_mean_that_cancels_prints_as_zero() -> None:
    # Run means 0.2, -0.2, 0.1, 0.1, grand mean 0.05. The steadiest levels are a=1 with
    # mean 0, b=2 with -0.05 and c=1 with 0.15: 0.05 - 0.05 - 0.1 + 0.1 = 0.
    text = "a,b,c,y1,y2\n1,1,1,0.1,0.3\n1,2,2,-0.3,-0.1\n2,1,2,-0.1,0.3\n2,2,1,0.0,0.2\n"
    out = report_on(text, "--goal", "target=0", "--outcome", "y1", "--outcome", "y2").out
    assert "a=1, b=2, c=1 — predicted mean 0 against a target of 0 (miss 0)" in out


def test_a_target_on_the_edge_of_the_range_is_inside_it() -> None:
    # By hand 0.6 / 3 = 0.2 for both levels, the target itself; in binary one is a digit off.
    text = "k,y1,y2,y3\na,0.1,0.2,0.3\nb,0.1,0.25,0.25\na,0.1,0.2,0.3\nb,0.1,0.25,0.25\n"
    columns = ["--outcome", "y1", "--outcome", "y2", "--outcome", "y3"]
    assert "outside the range" not in report_on(text, "--goal", "target=0.2", *columns).out
    assert "outside the range" in report_on(text, "--goal", "target=0.19", *columns).out


def test_a_level_that_ties_is_picked_alike_in_every_unit() -> None:
    # By hand: the ratios at a level average -10 log10 of the product of its outcomes.
    # b=1 has 2 * 6 = 12 and b=2 has 3 * 4 = 12, so they tie and the first is named.
    for outcomes in (("2", "3", "6", "4"), ("0.2", "0.3", "0.6", "0.4")):
        rows = [{"a": "1122"[i], "b": "1212"[i], "y": y} for i, y in enumerate(outcomes)]
        assert "Predicted optimum: a=1, b=1." in analyze(
            rows, ["a", "b"], ["y"], [], "minimize", None
        )


def test_factors_that_tie_are_ranked_alike_in_every_unit() -> None:
    # Mean^2 / variance by hand: 4.5, 25/18, 12.5, 4.5. The products over a level are
    # 6.25 and 56.25 for a, 56.25 and 6.25 for b: the same delta, 10 log10(9) / 2.
    sheet = (("1", "2"), ("1", "4"), ("6", "4"), ("3", "6"))
    for prefix in ("", "0."):
        rows = [
            {"a": "1122"[i], "b": "1212"[i], "y1": prefix + y1, "y2": prefix + y2}
            for i, (y1, y2) in enumerate(sheet)
        ]
        report = analyze(rows, ["a", "b"], ["y1", "y2"], [], "target", 1.0)
        assert "Ranked by effect size: a, b." in report


def test_equal_sizes_keep_their_order_despite_rounding() -> None:
    # 0.3 - 0.2 = 0.1 by hand; the floats differ in the last digit.
    rates = {"a": 0.1, "b": 0.3 - 0.2, "c": 1.0}
    assert len(set(rates.values())) == 3
    for names in (["a", "b", "c"], ["b", "a", "c"]):
        ordered = descending(names, lambda name: rates[name], 1e-12)
        assert ordered == ["c", *names[:2]]


VERDICTS: Final = re.compile(
    r"^\| f\d \|.*\| ([01]\.\d{3}) \|$|(Ranked by effect size: .*|Predicted optimum: [^—.]*"
    r"|[12]\. (?:Stability|Steering): [^—]*|noise for [^:]*|convenience: .*"
    r"|outside the range|hole in the balance)",
    re.MULTILINE,
)


def test_the_unit_and_the_order_of_repeats_do_not_change_the_verdicts() -> None:
    """Small outcomes on purpose: they tie often, and a tie is where rounding decides."""
    dice = random.Random(7)
    for _ in range(60):
        table = TABLES[dice.choice(["L4", "L8", "L9"])]
        goal = dice.choice([None, "minimize", "maximize", "target"])
        exact = [[Fraction(value) for value in dice.sample(range(1, 9), 2)] for _ in table]
        target = sum(exact[0], Fraction()) / 2
        tracking = dice.randrange(3)

        def verdicts(
            runs: list[list[Fraction]],
            target: Fraction,
            table: Sequence[Sequence[int]] = table,
            goal: str | None = goal,
            tracking: int = tracking,
        ) -> list[tuple[str, str]]:
            rows = [
                {f"f{i}": str(level) for i, level in enumerate(levels[:3])}
                | {f"y{i}": repr(float(value)) for i, value in enumerate(runs[run])}
                | {"cov_t": str(levels[tracking])}
                for run, levels in enumerate(table)
            ]
            factors = ["f0", "f1", "f2"]
            report = analyze(rows, factors, ["y0", "y1"], ["cov_t"], goal, float(target))
            return VERDICTS.findall(report)

        with mock.patch("analyze.PERMUTATIONS", 40):
            expected = verdicts(exact, target)
            assert len(expected) > 3
            assert verdicts([run[::-1] for run in exact], target) == expected
            for unit in (Fraction(3), Fraction(1, 10), Fraction(1, 3), Fraction(10**6)):
                scaled = [[value * unit for value in run] for run in exact]
                assert verdicts(scaled, target * unit) == expected, (unit, exact, goal)
            if goal is None:
                shifted = [[value + Fraction(1, 3) for value in run] for run in exact]
                assert verdicts(shifted, target) == expected, (exact, goal)


def test_ordering_measures_every_item_a_fixed_number_of_times() -> None:
    # The settings to choose from can be thousands, all with a different miss.
    measured = []

    def size(item: int) -> float:
        measured.append(item)
        return float(item)

    assert descending(range(4096), size, 0.5)[0] == 4095
    assert len(measured) <= 3 * 4096


def test_outcomes_whose_sum_overflows_are_still_reported() -> None:
    # 1.5e308 + 1.5e308 is infinite in floats, so the delta is not a number.
    rows = [{"k": "1122"[i], "y": "1.5e308"} for i in range(4)]
    assert "Ranked by effect size: k." in analyze(rows, ["k"], ["y"], [], None, None)


def test_deltas_beyond_the_digits_of_the_outcome_count_as_equal() -> None:
    # By hand: (5.5 + 6.5 + 2.5) / 3 - (1.5 + 3 + 5.5 + 7.5) / 4 = 11/24. Of the 35 ways to
    # pick three runs 30 reach that delta and one more has 10/24. On top of 1.01e12 the
    # margin of 14 repeats is 0.050, more than the 1/24 between them, so that one ties.
    repeats = ((5, 6), (9, 4), (1, 4), (1, 2), (5, 1), (6, 5), (7, 8))
    for common, reached in ((0, 30), (1_010_000_000_900, 31)):
        rows = [
            {"k": "1112222"[i], "y1": str(common + y1), "y2": str(common + y2)}
            for i, (y1, y2) in enumerate(repeats)
        ]
        report = analyze(rows, ["k"], ["y1", "y2"], [], None, None)
        line = next(x for x in report.splitlines() if x.startswith("| k |"))
        assert abs(float(line.split("|")[-2]) - reached / 35) < 0.012, line


def test_repeats_are_shown_as_recorded() -> None:
    sheet = "k,y1,y2\nlo,134217728,134217729.5\nhi,1e6,0.0000125\n"
    out = report_on(sheet, "--goal", "minimize").out
    assert "| 1 | 134217728, 134217729.5 |" in out
    assert "| 2 | 1000000, 0.0000125 |" in out


def test_a_run_with_one_failed_repeat_is_described_as_such() -> None:
    # a=1 measured 10 once and failed once; its mean must come from the other two runs.
    rows = [{**row, "y1": "20", "y2": "22"} for row in L9_ROWS]
    rows[0].update(y1="10", y2="fail")
    rows[4].update(y1="fail", y2="fail")
    report = analyze(rows, ["a", "b"], ["y1", "y2"], [], None, None)
    assert "**In 2 of 9 runs at least one repeat produced no measurement**" in report
    assert "1 of them measured something in another repeat" in report
    assert "runs produced no measurement**" not in report
    # (20 + 22) / 2 = 21 for every surviving run, the discarded 10 included nowhere.
    assert "| a | 1: 21 | 2: 21 | 3: 21 | 0 |" in report


def test_outcome_names_are_guessed_only_without_a_result_column() -> None:
    named = classify(["run", "time_limit", "Result_1", "result_2", "latency"], [], [])
    assert named == (["time_limit", "latency"], ["Result_1", "result_2"], [])
    guessed = classify(["run", "os", "latency_1", "latency_2"], [], [])
    assert guessed == (["os"], ["latency_1", "latency_2"], [])


def test_only_one_column_numbers_the_runs() -> None:
    assert classify(["run", "Run", "result"], [], []).factors == ["Run"]


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"{name}: ok")
