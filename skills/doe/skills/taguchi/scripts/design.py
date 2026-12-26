"""Pick the smallest Taguchi array that fits the factors and render the run sheet.

Usage: design.py "os=ubuntu,macos" "node=18,20" "lockfile=frozen,fresh"
       design.py "gc=on,off" "pool=8,16,32" --json

Every factor takes 2 or 3 levels. A 2-level factor placed in a 3-level column
is dummy-treated (level 3 repeats level 1); the sheet says which factors that
happened to, because their level means rest on unequal run counts.

The point of the script is that nobody retypes an array by hand: the tables
self-check for pairwise balance at import (arrays.py), the assignment is
mechanical, and the sheet comes out with concrete values already substituted.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Iterable, Mapping, Sequence
from typing import Final, NamedTuple

from analyze import RESULT_COLUMN, RUN_COLUMN
from arrays import TABLES, levels_per_column

# Smallest first; the first array that fits wins.
CANDIDATES: Final = ["L4", "L8", "L9", "L12", "L18"]

# Reserved: analyze.py reads a column with this prefix as a covariate, so a
# factor carrying it would be dropped from the ranking instead of ranked.
COVARIATE_PREFIX: Final = "cov_"

Factors = dict[str, list[str]]


class Slot(NamedTuple):
    """Where a factor sits: an array column, dummy-treated or not."""

    column: int
    dummy: bool


Placement = dict[str, Slot]


class Selection(NamedTuple):
    array: str
    placement: Placement


class Arguments(argparse.Namespace):
    spec: list[str]
    array: str | None
    json: bool


def parse_spec(args: Iterable[str]) -> Factors:
    factors: Factors = {}
    for arg in args:
        name, _, rest = arg.partition("=")
        name = name.strip()
        levels = [lv.strip() for lv in rest.split(",")]
        if levels[-1] == "":
            levels.pop()
        if name and "" in levels:
            raise ValueError(f"{name} has an empty level: {arg!r} — give it a name, such as `none`")
        if not name or len(levels) < 2:
            raise ValueError(f"factor needs a name and 2+ levels: {arg!r}")
        if name in factors:
            raise ValueError(f"duplicate factor: {name}")
        if name.lower().startswith(COVARIATE_PREFIX):
            raise ValueError(
                f"{name}: {COVARIATE_PREFIX!r} marks a covariate column in the "
                "results CSV, so a factor cannot start with it — rename it"
            )
        if name.lower() == RUN_COLUMN or RESULT_COLUMN.fullmatch(name):
            raise ValueError(
                f"{name}: the results CSV uses this name for a column of its own, "
                "so a factor cannot have it — rename it"
            )
        if len(set(levels)) != len(levels):
            raise ValueError(f"duplicate level in factor: {arg!r}")
        if len(levels) > 3:
            raise ValueError(
                f"{name} has {len(levels)} levels; Taguchi arrays take 2 or 3 — "
                "drop a level or use the pairwise skill for arbitrary mixes"
            )
        factors[name] = levels
    if len(factors) < 3:
        raise ValueError("need 3+ factors; one factor is a bisection, two are a 4-run factorial")
    return factors


def assign(factors: Factors, array_name: str) -> Placement | None:
    """Map factors onto columns, or return None if the array cannot hold them.

    3-level factors take 3-level columns. 2-level factors prefer a real
    2-level column and fall back to dummy treatment in a 3-level one.
    """
    columns = levels_per_column(TABLES[array_name])
    free2 = [i for i, lv in enumerate(columns) if lv == 2]
    free3 = [i for i, lv in enumerate(columns) if lv == 3]
    placement: Placement = {}
    for name, levels in factors.items():
        if len(levels) == 3:
            if not free3:
                return None
            placement[name] = Slot(free3.pop(0), dummy=False)
    for name, levels in factors.items():
        if len(levels) == 2:
            if free2:
                placement[name] = Slot(free2.pop(0), dummy=False)
            elif free3:
                placement[name] = Slot(free3.pop(0), dummy=True)
            else:
                return None
    return placement


def select(factors: Factors, forced: str | None = None) -> Selection:
    for name in [forced] if forced else CANDIDATES:
        if name not in TABLES:
            raise ValueError(f"unknown array: {name}")
        placement = assign(factors, name)
        if placement:
            return Selection(name, placement)
    if forced:
        raise ValueError(
            f"{forced} has no room for these factors — drop --array and the "
            "smallest one that fits is picked for you"
        )
    raise ValueError(
        "no array below L18 fits these factors — shrink the suspect list first "
        "(the shrink skill), or split the factors across two experiments"
    )


def value_of(levels: Sequence[str], dummy: bool, level: int) -> str:
    """Level index from the array to a concrete value; dummy 3 repeats level 1."""
    if dummy and level == 3:
        return levels[0]
    return levels[level - 1]


def build(factors: Factors, array_name: str, placement: Placement) -> list[dict[str, str]]:
    return [
        {
            name: value_of(factors[name], slot.dummy, row[slot.column])
            for name, slot in placement.items()
        }
        for row in TABLES[array_name]
    ]


def cell(value: str) -> str:
    """Text that stays inside its table cell."""
    return " ".join(value.splitlines()).replace("\\", "\\\\").replace("|", "\\|")


def render(
    factors: Factors, array_name: str, placement: Placement, runs: Sequence[Mapping[str, str]]
) -> str:
    names = list(factors)
    full = 1
    for levels in factors.values():
        full *= len(levels)
    out = [
        f"**{array_name}** — {len(runs)} runs "
        f"(full factorial: {full}), columns "
        + ", ".join(f"{n}={chr(ord('A') + placement[n].column)}" for n in names),
        "",
        "| Run | " + " | ".join(cell(n) for n in names) + " | Result |",
        "| --- | " + " | ".join("---" for _ in names) + " | --- |",
    ]
    for i, run in enumerate(runs, 1):
        out.append(f"| {i} | " + " | ".join(cell(run[n]) for n in names) + " | |")
    dummies = [n for n in names if placement[n].dummy]
    if dummies:
        out += [
            "",
            "Dummy-treated (2 levels in a 3-level column, first level repeated): "
            + ", ".join(dummies)
            + ". Coverage holds and the level means stay unbiased, but they rest "
            "on unequal run counts — rank those factors against the others only "
            "when their effect clears the noise floor by a margin.",
        ]
    savings = full / len(runs)
    if savings < 3:
        out += [
            "",
            f"Only {savings:.1f}x cheaper than the full factorial ({full} runs). "
            "If a run is not genuinely expensive, run the factorial instead and "
            "read the interactions directly.",
        ]
    return "\n".join(out)


def main(argv: Sequence[str]) -> None:
    parser = argparse.ArgumentParser(
        description="Render a Taguchi run sheet for 2- and 3-level factors."
    )
    parser.add_argument("spec", nargs="+", metavar="factor=l1,l2[,l3]")
    parser.add_argument("--array", help="force an array (L4, L8, L9, L12, L18)")
    parser.add_argument("--json", action="store_true", help="emit runs as JSON")
    opts = parser.parse_args(argv, namespace=Arguments())

    factors = parse_spec(opts.spec)
    array_name, placement = select(factors, opts.array)
    runs = build(factors, array_name, placement)
    if opts.json:
        print(
            json.dumps(
                {
                    "array": array_name,
                    "factors": factors,
                    "dummy_treated": [n for n, slot in placement.items() if slot.dummy],
                    "runs": runs,
                },
                indent=2,
            )
        )
    else:
        print(render(factors, array_name, placement, runs))


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (ValueError, AssertionError) as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(2) from None
