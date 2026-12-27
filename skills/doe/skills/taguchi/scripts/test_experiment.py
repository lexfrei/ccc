"""Runnable with pytest or directly: python3 test_experiment.py"""

from __future__ import annotations

import csv
import json
import os
import tempfile
from typing import Final
from unittest import mock

from experiment import (
    State,
    create,
    describe,
    listing,
    load,
    outstanding,
    path_for,
    record,
    save,
    slugify,
    to_csv,
)
from run_cli import run_cli

FACTORS: Final = ["os=ubuntu,macos", "node=18,20", "cache=warm,cold"]


def fresh(store: str, repeats: int = 1) -> State:
    return create("flaky lockfile", FACTORS, "a hypothesis", repeats, None, store)


def test_slugify() -> None:
    assert slugify("Flaky lockfile — CI only") == "flaky-lockfile-ci-only"
    assert len(slugify("x" * 200)) == 60
    try:
        slugify("!!!")
    except ValueError:
        return
    raise AssertionError("accepted a title with no usable characters")


def test_create_writes_the_sheet() -> None:
    with tempfile.TemporaryDirectory() as store:
        state = fresh(store)
        assert state["array"] == "L4"
        assert len(state["runs"]) == 4
        assert load("flaky-lockfile", store) == state
        assert {run["values"]["os"] for run in state["runs"]} == {"ubuntu", "macos"}


def test_second_experiment_with_the_same_title_is_refused() -> None:
    with tempfile.TemporaryDirectory() as store:
        fresh(store)
        try:
            fresh(store)
        except ValueError:
            return
        raise AssertionError("overwrote an existing experiment")


def test_record_appends_then_replaces() -> None:
    with tempfile.TemporaryDirectory() as store:
        state = fresh(store, repeats=2)
        record(state, 1, ["fail"], ["region=eu"])
        record(state, 1, ["pass"], [])
        assert state["runs"][0]["results"] == ["fail", "pass"]
        assert state["runs"][0]["covariates"] == {"region": "eu"}
        record(state, 1, ["fail"], [], replace=True)
        assert state["runs"][0]["results"] == ["fail"]
        rejected: list[tuple[int, list[str], list[str]]] = [
            (9, ["fail"], []),
            (1, ["fail"], ["region"]),
        ]
        for bad in rejected:
            try:
                record(state, *bad)
            except ValueError:
                continue
            raise AssertionError(f"accepted {bad}")


def test_outstanding_counts_repeats() -> None:
    with tempfile.TemporaryDirectory() as store:
        state = fresh(store, repeats=2)
        assert outstanding(state) == [1, 2, 3, 4]
        record(state, 1, ["pass"], [])
        assert outstanding(state) == [1, 2, 3, 4]
        record(state, 1, ["pass"], [])
        assert outstanding(state) == [2, 3, 4]


def test_csv_pads_repeats_and_carries_covariates() -> None:
    with tempfile.TemporaryDirectory() as store:
        state = fresh(store, repeats=2)
        record(state, 1, ["120", "125"], ["region=eu"])
        record(state, 2, ["130"], [])
        lines = to_csv(state).splitlines()
        assert lines[0] == "run,os,node,cache,result_1,result_2,cov_region"
        assert lines[1].endswith("120,125,eu")
        assert lines[2].endswith("130,,")


def test_describe_demands_baselines_then_stops() -> None:
    with tempfile.TemporaryDirectory() as store:
        state = fresh(store)
        assert "Baselines not recorded" in describe(state)
        state["baselines"] = {"good": "pass", "bad": "fail"}
        assert "Baselines not recorded" not in describe(state)
        state["baselines"] = {"good": "fail", "bad": "fail"}
        assert "contradicts the setup" in describe(state)


def test_listing_and_close() -> None:
    with tempfile.TemporaryDirectory() as store:
        state = fresh(store)
        assert "0/4 runs done" in listing(store)
        state["status"] = "closed"
        save(state, store)
        assert "closed" in listing(store)
        assert listing(store + "/nowhere").startswith("no ")


def test_missing_experiment_is_a_clear_error() -> None:
    with tempfile.TemporaryDirectory() as store:
        try:
            load("nope", store)
        except ValueError as error:
            assert "no experiment" in str(error)
            return
        raise AssertionError("loaded an experiment that does not exist")


def test_csv_quotes_a_value_holding_a_comma() -> None:
    with tempfile.TemporaryDirectory() as store:
        state = fresh(store)
        record(state, 1, ["fail"], ["region=eu,west"])
        rows = list(csv.reader(to_csv(state).splitlines()))
        assert len({len(row) for row in rows}) == 1
        assert rows[1][-1] == "eu,west"


def test_repeats_below_one_is_refused() -> None:
    with tempfile.TemporaryDirectory() as store:
        try:
            create("zero repeats", FACTORS, "", 0, None, store)
        except ValueError:
            return
        raise AssertionError("opened an experiment no row can ever finish")


def test_outstanding_takes_a_repeat_override() -> None:
    with tempfile.TemporaryDirectory() as store:
        state = fresh(store)
        record(state, 1, ["pass"], [])
        assert outstanding(state) == [2, 3, 4]
        assert outstanding(state, 2) == [1, 2, 3, 4]


def test_covariates_ship_prefixed_so_analyze_never_ranks_them() -> None:
    from analyze import classify

    with tempfile.TemporaryDirectory() as store:
        state = fresh(store)
        record(state, 1, ["10"], ["region=eu"])
        header = to_csv(state).splitlines()[0].split(",")
        assert "cov_region" in header and "region" not in header
        factors, _, covariates = classify(header, [], [])
        assert covariates == ["cov_region"]
        assert "cov_region" not in factors


def test_an_experiment_from_new_to_close() -> None:
    with tempfile.TemporaryDirectory() as store:

        def cli(*argv: str) -> str:
            code, out, err = run_cli("experiment.py", "--store", store, *argv)
            assert (code, err) == (0, ""), err
            return out

        assert cli("list") == f"{store}/ is empty\n"
        factors = [part for spec in FACTORS for part in ("--factor", spec)]
        out = cli("new", "Flaky lockfile", *factors, "--hypothesis", "node 18")
        assert out.startswith(f"{store}/flaky-lockfile.json\n\n**Flaky lockfile**")
        assert "Hypothesis: node 18" in out
        assert "4 run(s) still open: 1, 2, 3, 4." in out
        assert "Baselines not recorded" in cli("baseline", "flaky-lockfile", "--good", "pass")
        assert "Baselines: good=pass, bad=fail" in cli(
            "baseline", "flaky-lockfile", "--bad", "fail"
        )
        for run in "1234":
            out = cli("record", "flaky-lockfile", "--run", run, "--result", "pass")
        assert "Every row is in." in out
        assert cli("show", "flaky-lockfile") == out
        assert cli("csv", "flaky-lockfile").splitlines()[1] == "1,ubuntu,18,warm,pass"
        assert "Verdict: innocent" in cli("close", "flaky-lockfile", "--verdict", "innocent")
        with open(f"{store}/notes.txt", "w") as handle:
            handle.write("not a journal")
        assert cli("list") == (
            "flaky-lockfile               closed   L4   4/4 runs done — Flaky lockfile\n"
        )


def test_cli_reports_a_missing_experiment() -> None:
    with tempfile.TemporaryDirectory() as store:
        code, out, err = run_cli("experiment.py", "--store", store, "show", "nope")
        assert (code, out) == (2, "")
        assert err == f"error: no experiment 'nope' in {store}/ — `list` shows them\n"


def test_a_damaged_journal_is_named_in_the_error() -> None:
    with tempfile.TemporaryDirectory() as store:
        fresh(store)
        path = f"{store}/flaky-lockfile.json"
        with open(path) as handle:
            good = handle.read()
        damaged = {
            "": "Expecting value",
            "[]": "not a JSON object",
            "{}": "'slug' is missing",
            good.replace('"runs"', '"rans"'): "'runs' is missing",
            good.replace('"repeats": 1', '"repeats": "2"'): "'repeats' has the wrong type",
            good.replace('"good": null', '"good": 5'): "'good' has the wrong type",
            good.replace('"node": "18"', '"nide": "18"', 1): "'node' is missing",
            good[: good.index('"runs"')]
            + '"runs": [7], "verdict": null}': "a run is not an object",
        }
        for text, message in damaged.items():
            with open(path, "w") as handle:
                handle.write(text)
            for command in (["show", "flaky-lockfile"], ["list"]):
                code, out, err = run_cli("experiment.py", "--store", store, *command)
                assert (code, out) == (2, ""), message
                assert err.startswith(f"error: {path} is not a usable journal: "), err
                assert message in err, err


def test_numbers_typed_into_a_journal_by_hand_are_read() -> None:
    with tempfile.TemporaryDirectory() as store:
        state = fresh(store)
        path = f"{store}/flaky-lockfile.json"
        with open(path) as handle:
            text = handle.read().replace('"repeats": 1,', "").replace('"node": "18"', '"node": 18')
        with open(path, "w") as handle:
            handle.write(text.replace('"results": []', '"results": [2.5]', 1))
        loaded = load("flaky-lockfile", store)
        assert loaded["repeats"] == 1
        assert loaded["runs"][0]["results"] == ["2.5"]
        assert loaded["runs"][1:] == state["runs"][1:]
        assert "| 1 | ubuntu | 18 | warm | 2.5 |" in describe(loaded)


def test_a_symlinked_journal_is_saved_where_it_points() -> None:
    with tempfile.TemporaryDirectory() as store, tempfile.TemporaryDirectory() as elsewhere:
        state = fresh(store)
        link, target = path_for("flaky-lockfile", store), os.path.join(elsewhere, "journal.json")
        os.rename(link, target)
        os.symlink(target, link)
        save({**state, "status": "closed"}, store)
        assert os.path.islink(link)
        with open(target) as handle:
            assert json.load(handle)["status"] == "closed"


def test_an_interrupted_save_keeps_the_previous_journal() -> None:
    with tempfile.TemporaryDirectory() as store:
        state = fresh(store)
        with mock.patch.object(json, "dump", side_effect=KeyboardInterrupt):
            try:
                save({**state, "status": "closed"}, store)
            except KeyboardInterrupt:
                assert load("flaky-lockfile", store) == state
                return
        raise AssertionError("the interruption did not happen")


def test_blank_outcomes_and_covariates_are_refused() -> None:
    row = ("record", "flaky-lockfile", "--run", "1")
    for argv in (
        (*row, "--result", ""),
        (*row, "--result", " "),
        (*row, "--result", "pass", "--covariate", "=eu"),
        (*row, "--result", "pass", "--covariate", "region= "),
        ("baseline", "flaky-lockfile", "--good", "", "--bad", "fail"),
    ):
        with tempfile.TemporaryDirectory() as store:
            state = fresh(store)
            code, out, err = run_cli("experiment.py", "--store", store, *argv)
            assert (code, out) == (2, ""), argv
            assert "empty" in err or "covariate needs name=value" in err, err
            assert load("flaky-lockfile", store) == state, argv


def test_pipes_and_line_breaks_do_not_break_the_table() -> None:
    with tempfile.TemporaryDirectory() as store:
        specs = ["a|b=x|y,z\nw", "node=18,20", "cache=warm,cold"]
        state = create("odd names", specs, "", 1, None, store)
        record(state, 1, ["p|q\nr"], [])
        table = [line for line in describe(state).splitlines() if line.startswith("|")]
        assert table[0] == "| Run | a\\|b | node | cache | Results |"
        assert table[2] == "| 1 | x\\|y | 18 | warm | p\\|q r |"
        assert table[4] == "| 3 | z w | 18 | cold | — |"
        assert len(table) == 6


def test_a_contradicting_baseline_is_noticed_in_any_spelling() -> None:
    with tempfile.TemporaryDirectory() as store:
        state = fresh(store)
        for good, bad, contradicts in (
            ("FAIL", "fail", True),
            ("broken", "fail", True),
            ("pass", "OK", True),
            ("Pass", "bad", False),
            ("0", "1", False),
            ("120", "300", False),
        ):
            state["baselines"] = {"good": good, "bad": bad}
            assert ("contradicts the setup" in describe(state)) == contradicts, (good, bad)


def test_factors_named_like_outcomes_are_ranked_as_factors() -> None:
    """Every name the analysis reads as an outcome when a sheet has no result column."""
    from analyze import OUTCOME_HINTS

    for hint in OUTCOME_HINTS:
        if hint == "result":
            continue
        with tempfile.TemporaryDirectory() as store:
            specs = [f"{hint}=5,10", f"{hint}_limit=1,2", "cache=warm,cold"]
            state = create("hints", specs, "", 1, None, store)
            for index, outcome in enumerate(("pass", "pass", "fail", "fail"), 1):
                record(state, index, [outcome], [])
            path = f"{store}/results.csv"
            with open(path, "w") as handle:
                handle.write(to_csv(state))
            code, out, err = run_cli("analyze.py", path)
            assert (code, err) == (0, ""), hint
            assert "Binary outcome: 2 of 4 runs failed." in out, hint
            assert f"every failure sits at **{hint}=10**" in out, hint


def test_a_sheet_designed_before_the_columns_moved_is_analyzed_by_its_rows() -> None:
    """Four 2-level factors in columns A to D, with the report version 2.4 gave for them."""
    specs = ["os=ubuntu,macos", "node=18,20", "lockfile=frozen,fresh", "cache=warm,cold"]
    rows = ["1111", "1112", "1221", "1222", "2121", "2122", "2211", "2212"]
    outcomes = ["101", "113", "140", "152", "107", "122", "133", "160"]
    with tempfile.TemporaryDirectory() as store:
        state = create("old", specs, "", 1, None, store)
        assert state["columns"] == {"os": "A", "node": "B", "lockfile": "D", "cache": "G"}
        state["columns"] = {"os": "A", "node": "B", "lockfile": "C", "cache": "D"}
        for run, row in enumerate(rows):
            state["runs"][run]["values"] = {
                name: levels[int(row[i]) - 1]
                for i, (name, levels) in enumerate(state["factors"].items())
            }
            record(state, run + 1, [outcomes[run]], [])
        save(state, store)
        path = f"{store}/results.csv"
        with open(path, "w") as handle:
            handle.write(to_csv(load("old", store)))
        code, out, err = run_cli("analyze.py", path)
    assert (code, err) == (0, "")
    assert "| os | ubuntu: 126.5 | macos: 130.5 | 4 | 0.814 |" in out
    assert "| node | 18: 110.75 | 20: 146.25 | 35.5 | 0.029 |" in out
    assert "| lockfile | frozen: 126.75 | fresh: 130.25 | 3.5 | 0.834 |" in out
    assert "| cache | warm: 120.25 | cold: 136.75 | 16.5 | 0.322 |" in out
    assert "Ranked by effect size: node, cache, os, lockfile." in out


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"{name}: ok")
