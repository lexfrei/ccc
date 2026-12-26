"""The experiment journal: a designed run plan that survives the session.

Usage:
  experiment.py new "flaky lockfile" --factor "os=ubuntu,macos" \
      --factor "node=18,20" --factor "cache=warm,cold" --repeats 2
  experiment.py list
  experiment.py show flaky-lockfile
  experiment.py baseline flaky-lockfile --good pass --bad fail
  experiment.py record flaky-lockfile --run 3 --result fail --covariate region=eu
  experiment.py csv flaky-lockfile | tee results.csv
  experiment.py close flaky-lockfile --verdict "node 18 with a fresh lockfile"

An array is 8-18 runs of CI round-trips: hours, often days, and more than one
session. Everything the analysis needs — the hypothesis, the column
assignment, which rows are done, the covariates, the baselines — lives in
.doe/<slug>.json instead of in a chat log that will be gone by the time the
last row finishes.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import sys
from collections.abc import Sequence
from datetime import datetime
from typing import Final, TypedDict, cast

from analyze import FAIL_WORDS, PASS_WORDS
from design import COVARIATE_PREFIX, build, cell, parse_spec, select

STORE: Final = ".doe"

# Without the digits: a baseline of 0 errors is a measurement and a good one.
FAILED: Final = FAIL_WORDS - {"0"}
PASSED: Final = PASS_WORDS - {"1"}


class Baselines(TypedDict):
    good: str | None
    bad: str | None


class Run(TypedDict):
    run: int
    values: dict[str, str]
    results: list[str]
    covariates: dict[str, str]


class State(TypedDict):
    """The journal file, key for key."""

    slug: str
    title: str
    hypothesis: str
    created: str
    updated: str
    status: str
    array: str
    repeats: int
    factors: dict[str, list[str]]
    columns: dict[str, str]
    dummy_treated: list[str]
    baselines: Baselines
    runs: list[Run]
    verdict: str | None


class Arguments(argparse.Namespace):
    """Command-line options; each subcommand sets only its own."""

    store: str
    command: str
    title: str
    factor: list[str]
    hypothesis: str
    repeats: int
    array: str | None
    slug: str
    good: str | None
    bad: str | None
    run: int
    result: list[str]
    covariate: list[str]
    replace: bool
    verdict: str


def slugify(title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    if not slug:
        raise ValueError("title has no usable characters for a slug")
    return slug[:60]


def path_for(slug: str, store: str = STORE) -> str:
    return os.path.join(store, f"{slug}.json")


def parse_state(text: str) -> State:
    """Read a journal, refusing one that lacks what the commands rely on."""
    state: object = json.loads(text)
    if not isinstance(state, dict):
        raise ValueError("it is not a JSON object")

    def need(holder: dict[str, object], key: str, kind: type | tuple[type, ...]) -> None:
        if key not in holder:
            raise ValueError(f"{key!r} is missing")
        if not isinstance(holder[key], kind):
            raise ValueError(f"{key!r} has the wrong type")

    for key in ("slug", "title", "hypothesis", "status", "array"):
        need(state, key, str)
    need(state, "verdict", (str, type(None)))
    need(state, "factors", dict)
    need(state, "baselines", dict)
    need(state, "runs", list)
    state.setdefault("repeats", 1)
    need(state, "repeats", int)
    for side in ("good", "bad"):
        need(state["baselines"], side, (str, type(None)))
    for run in state["runs"]:
        if not isinstance(run, dict):
            raise ValueError("a run is not an object")
        need(run, "run", int)
        need(run, "values", dict)
        need(run, "results", list)
        need(run, "covariates", dict)
        for name in state["factors"]:
            need(run["values"], name, (str, int, float))
        # A number typed in by hand means the same as the quoted one.
        run["values"] = {name: str(value) for name, value in run["values"].items()}
        run["results"] = [str(result) for result in run["results"]]
        run["covariates"] = {name: str(value) for name, value in run["covariates"].items()}
    return cast("State", state)


def load(slug: str, store: str = STORE) -> State:
    path = path_for(slug, store)
    try:
        with open(path) as handle:
            return parse_state(handle.read())
    except FileNotFoundError:
        raise ValueError(f"no experiment {slug!r} in {store}/ — `list` shows them") from None
    except (ValueError, RecursionError) as error:
        raise ValueError(f"{path} is not a usable journal: {error}") from None


def save(state: State, store: str = STORE) -> None:
    os.makedirs(store, exist_ok=True)
    path = os.path.realpath(path_for(state["slug"], store))
    # Truncating in place would lose the whole array to a crash during the write.
    partial = f"{path}.tmp"
    with open(partial, "w") as handle:
        json.dump(state, handle, indent=2)
        handle.write("\n")
    os.replace(partial, path)


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def create(
    title: str,
    specs: Sequence[str],
    hypothesis: str,
    repeats: int,
    array: str | None,
    store: str = STORE,
) -> State:
    if repeats < 1:
        raise ValueError("--repeats is runs per row: 1 or more, not 0")
    factors = parse_spec(specs)
    name, placement = select(factors, array)
    runs = build(factors, name, placement)
    state: State = {
        "slug": slugify(title),
        "title": title,
        "hypothesis": hypothesis or "",
        "created": now(),
        "updated": now(),
        "status": "open",
        "array": name,
        "repeats": repeats,
        "factors": factors,
        "columns": {n: chr(ord("A") + slot.column) for n, slot in placement.items()},
        "dummy_treated": [n for n, slot in placement.items() if slot.dummy],
        "baselines": {"good": None, "bad": None},
        "runs": [
            {"run": i, "values": values, "results": [], "covariates": {}}
            for i, values in enumerate(runs, 1)
        ],
        "verdict": None,
    }
    if os.path.exists(path_for(state["slug"], store)):
        raise ValueError(
            f"{path_for(state['slug'], store)} exists — pick another title, or "
            "`show` it: an unfinished experiment is worth resuming, not restarting"
        )
    save(state, store)
    return state


def outstanding(state: State, repeats: int | None = None) -> list[int]:
    """Rows that still owe results. `repeats` overrides the journal's own count,
    so `run.py --repeats N` tops a half-filled sheet up to N instead of asking
    the journal how many it once wanted."""
    target = max(1, state.get("repeats", 1) if repeats is None else repeats)
    return [run["run"] for run in state["runs"] if len(run["results"]) < target]


def describe(state: State) -> str:
    lines = [
        f"**{state['title']}** ({state['slug']}) — {state['status']}, "
        f"{state['array']}, {len(state['runs'])} runs x {state['repeats']} repeat(s)",
    ]
    if state["hypothesis"]:
        lines.append(f"Hypothesis: {state['hypothesis']}")
    good, bad = state["baselines"]["good"], state["baselines"]["bad"]
    if good is None or bad is None:
        lines.append(
            "**Baselines not recorded.** Run the known-good config (must pass) "
            "and the known-bad one (must fail) before spending the array: "
            "`baseline <slug> --good pass --bad fail`."
        )
    else:
        lines.append(f"Baselines: good={good}, bad={bad}")
        if good.strip().lower() in FAILED or bad.strip().lower() in PASSED:
            lines.append(
                "  A baseline contradicts the setup — the factor list or the "
                "levels are wrong, and the array cannot fix that."
            )
    names = list(state["factors"])
    lines.append("")
    lines.append("| Run | " + " | ".join(cell(n) for n in names) + " | Results |")
    lines.append("| --- | " + " | ".join("---" for _ in names) + " | --- |")
    for run in state["runs"]:
        results = ", ".join(cell(r) for r in run["results"]) or "—"
        lines.append(
            f"| {run['run']} | "
            + " | ".join(cell(run["values"][n]) for n in names)
            + f" | {results} |"
        )
    left = outstanding(state)
    lines.append("")
    if left:
        lines.append(
            f"{len(left)} run(s) still open: {', '.join(str(i) for i in left)}. "
            "Record them with `record`, or let `run.py` execute the sheet."
        )
    else:
        lines.append(
            "Every row is in. Next: `csv <slug> | tee results.csv` and `analyze.py results.csv`."
        )
    if state["verdict"]:
        lines.append(f"Verdict: {state['verdict']}")
    return "\n".join(lines)


def find_run(state: State, index: int) -> Run:
    for run in state["runs"]:
        if run["run"] == index:
            return run
    raise ValueError(f"run {index} is not in this array")


def record(
    state: State,
    run_index: int,
    results: Sequence[str],
    covariates: Sequence[str],
    replace: bool = False,
) -> State:
    run = find_run(state, run_index)
    if not all(result.strip() for result in results):
        raise ValueError("--result is empty — record what the run produced, or `fail`")
    if replace:
        run["results"] = list(results)
    else:
        run["results"].extend(results)
    for pair in covariates:
        name, _, value = pair.partition("=")
        if not name.strip() or not value.strip():
            raise ValueError(f"covariate needs name=value: {pair!r}")
        run["covariates"][name.strip()] = value.strip()
    state["updated"] = now()
    return state


def to_csv(state: State) -> str:
    names = list(state["factors"])
    covariates = covariate_names(state)
    width = max([len(run["results"]) for run in state["runs"]] + [1])
    # Covariates ship prefixed: the journal knows which columns were never
    # assigned to a array column, and analyze.py must not rank them as factors.
    header = [
        "run",
        *names,
        *(f"result_{i}" for i in range(1, width + 1)),
        *(f"{COVARIATE_PREFIX}{name}" for name in covariates),
    ]
    # csv.writer, not ",".join: a level or a covariate holding a comma, a quote
    # or a newline would otherwise emit a row wider than its header, and
    # analyze.py reads the shifted columns as data.
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(header)
    for run in state["runs"]:
        results = [str(r) for r in run["results"]] + [""] * (width - len(run["results"]))
        writer.writerow(
            [
                str(run["run"]),
                *(run["values"][n] for n in names),
                *results,
                *(run["covariates"].get(c, "") for c in covariates),
            ]
        )
    return buffer.getvalue().rstrip("\n")


def covariate_names(state: State) -> list[str]:
    return sorted({key for run in state["runs"] for key in run["covariates"]})


def listing(store: str = STORE) -> str:
    if not os.path.isdir(store):
        return f"no {store}/ directory — nothing designed here yet"
    lines: list[str] = []
    for entry in sorted(os.listdir(store)):
        if not entry.endswith(".json"):
            continue
        state = load(entry[:-5], store)
        left = outstanding(state)
        lines.append(
            f"{state['slug']:<28} {state['status']:<8} {state['array']:<4} "
            f"{len(state['runs']) - len(left)}/{len(state['runs'])} runs done"
            + (f" — {state['title']}" if state["title"] != state["slug"] else "")
        )
    return "\n".join(lines) or f"{store}/ is empty"


def parse_arguments(argv: Sequence[str]) -> Arguments:
    parser = argparse.ArgumentParser(description="Persist a designed experiment.")
    parser.add_argument("--store", default=STORE, help=f"journal directory ({STORE})")
    sub = parser.add_subparsers(dest="command", required=True)

    new = sub.add_parser("new", help="design an array and open the journal")
    new.add_argument("title")
    new.add_argument("--factor", action="append", default=[], required=True)
    new.add_argument("--hypothesis", default="")
    new.add_argument("--repeats", type=int, default=1)
    new.add_argument("--array", help="force an array (L4, L8, L9, L12, L18)")

    sub.add_parser("list", help="every experiment in the journal")

    show = sub.add_parser("show", help="status, sheet, what is still open")
    show.add_argument("slug")

    base = sub.add_parser("baseline", help="record the two mandatory baselines")
    base.add_argument("slug")
    base.add_argument("--good", help="outcome of the known-good config")
    base.add_argument("--bad", help="outcome of the known-bad config")

    rec = sub.add_parser("record", help="record the outcome of one run")
    rec.add_argument("slug")
    rec.add_argument("--run", type=int, required=True)
    rec.add_argument("--result", action="append", default=[], required=True)
    rec.add_argument("--covariate", action="append", default=[])
    rec.add_argument("--replace", action="store_true", help="overwrite, not append")

    csv_cmd = sub.add_parser("csv", help="emit the results for analyze.py")
    csv_cmd.add_argument("slug")

    close = sub.add_parser("close", help="close it out with the verdict")
    close.add_argument("slug")
    close.add_argument("--verdict", required=True)

    return parser.parse_args(argv, namespace=Arguments())


def main(argv: Sequence[str]) -> None:
    opts = parse_arguments(argv)
    store = opts.store
    if opts.command == "new":
        state = create(opts.title, opts.factor, opts.hypothesis, opts.repeats, opts.array, store)
        print(f"{path_for(state['slug'], store)}\n")
        print(describe(state))
    elif opts.command == "list":
        print(listing(store))
    elif opts.command == "show":
        print(describe(load(opts.slug, store)))
    elif opts.command == "baseline":
        state = load(opts.slug, store)
        if any(side is not None and not side.strip() for side in (opts.good, opts.bad)):
            raise ValueError("a baseline outcome is empty — record what the config produced")
        if opts.good is not None:
            state["baselines"]["good"] = opts.good
        if opts.bad is not None:
            state["baselines"]["bad"] = opts.bad
        state["updated"] = now()
        save(state, store)
        print(describe(state))
    elif opts.command == "record":
        state = record(
            load(opts.slug, store),
            opts.run,
            opts.result,
            opts.covariate,
            opts.replace,
        )
        save(state, store)
        print(describe(state))
    elif opts.command == "csv":
        print(to_csv(load(opts.slug, store)))
    else:
        state = load(opts.slug, store)
        state["status"] = "closed"
        state["verdict"] = opts.verdict
        state["updated"] = now()
        save(state, store)
        print(describe(state))


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (ValueError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(2) from None
