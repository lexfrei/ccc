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
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from fractions import Fraction
from functools import cache
from itertools import combinations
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


class Group(NamedTuple):
    """Three factors, and those of them whose level the other two settle."""

    members: tuple[str, ...]
    settled: list[str]


class Confounding(NamedTuple):
    full: list[Group]
    partial: int
    a3: Fraction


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


@cache
def _blend(
    first: tuple[str, ...], second: tuple[str, ...], third: tuple[str, ...]
) -> tuple[Fraction, tuple[bool, ...]]:
    """A3 of three balanced columns, and for each whether the other two settle it.

    A3 is chi-square over N of the level combinations against an even spread
    (Xu and Wu, "Generalized minimum aberration for asymmetrical fractional
    factorial designs", 2001): 0 when no interaction of two reaches the third.
    """
    n = len(first)
    seen = Counter((first[i], second[i], third[i]) for i in range(n))
    a, b, c = Counter(first), Counter(second), Counter(third)
    uneven = [Fraction(k * k, a[x] * b[y] * c[z]) for (x, y, z), k in seen.items()]
    others = [
        {(y, z) for _, y, z in seen},
        {(x, z) for x, _, z in seen},
        {(x, y) for x, y, _ in seen},
    ]
    return n * sum(uneven, Fraction(0)) - 1, tuple(len(pairs) == len(seen) for pairs in others)


def confounding(runs: Sequence[Mapping[str, str]]) -> Confounding:
    """What the choice of columns, the note under the sheet and --json all go by."""
    columns = {name: tuple(run[name] for run in runs) for name in runs[0]}
    full: list[Group] = []
    partial = 0
    total = Fraction(0)
    for names in combinations(columns, 3):
        a3, settled = _blend(*(columns[name] for name in names))
        total += a3
        if any(settled):
            full.append(Group(names, [name for i, name in enumerate(names) if settled[i]]))
        elif a3:
            partial += 1
    return Confounding(full, partial, total)


def placements(factors: Factors, array_name: str) -> Iterator[Placement]:
    """Every way to seat the factors; nothing when the array has no room.

    3-level factors take 3-level columns. 2-level factors prefer a real
    2-level column and fall back to dummy treatment in a 3-level one.
    """
    columns = levels_per_column(TABLES[array_name])
    free2 = [i for i, lv in enumerate(columns) if lv == 2]
    free3 = [i for i, lv in enumerate(columns) if lv == 3]
    three = [name for name, levels in factors.items() if len(levels) == 3]
    two = [name for name, levels in factors.items() if len(levels) == 2]
    real = min(len(two), len(free2))
    for threes in combinations(free3, len(three)):
        rest = [column for column in free3 if column not in threes]
        for dummies in combinations(rest, len(two) - real):
            for twos in combinations(free2, real):
                slots = [Slot(c, dummy=False) for c in (*threes, *twos)]
                slots += [Slot(c, dummy=True) for c in dummies]
                yield {name: slots[i] for i, name in enumerate([*three, *two])}


def assign(factors: Factors, array_name: str) -> Placement | None:
    """Map factors onto columns, or return None if the array cannot hold them.

    Fewest groups where two factors settle a third, then the lowest A3; the
    leftmost columns win a tie.
    """

    def cost(placement: Placement) -> tuple[int, Fraction]:
        found = confounding(build(factors, array_name, placement))
        return len(found.full), found.a3

    return min(placements(factors, array_name), key=cost, default=None)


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


def cell(value: str) -> str:
    """Text that stays inside its table cell."""
    return " ".join(value.splitlines()).replace("\\", "\\\\").replace("|", "\\|")


def aliases(found: Confounding) -> dict[str, list[list[str]]]:
    """Per factor, the pairs whose interaction looks exactly like its effect."""
    pairs: dict[str, list[list[str]]] = {}
    for group in found.full:
        for name in group.settled:
            pairs.setdefault(name, []).append([m for m in group.members if m != name])
    return pairs


def confounding_note(
    factors: Factors, array_name: str, runs: Sequence[Mapping[str, str]]
) -> list[str]:
    """What the sheet cannot tell apart and what to do about it; empty when nothing."""
    found = confounding(runs)
    lines: list[str] = []
    if found.full:
        lines += ["", "Confounded in this sheet:", ""]
        for name, pairs in aliases(found).items():
            shown = ", or of ".join(" and ".join(pair) for pair in pairs)
            lines.append(
                f"- the effect of {name} cannot be told apart from the interaction of {shown}"
            )
        lines += [
            "",
            "If such a factor stands out, the interaction may be the cause. "
            + remedy(factors, array_name),
        ]
    if found.partial:
        lines += [
            "",
            f"Partly confounded groups of three factors: {found.partial}. In each, an interaction "
            "of two shifts the effect of the third: confirm a middling effect with a full "
            "factorial of the suspects, or drop a factor you can rule out.",
        ]
    return lines


def remedy(factors: Factors, array_name: str) -> str:
    for name in CANDIDATES[CANDIDATES.index(array_name) + 1 :]:
        placement = assign(factors, name)
        if placement and not confounding(build(factors, name, placement)).full:
            return (
                f"To tell them apart, use `--array {name}` ({len(TABLES[name])} runs) "
                "or drop a factor you can rule out."
            )
    return "No larger array here tells them apart: drop a factor you can rule out."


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
    out += confounding_note(factors, array_name, runs)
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
                    "confounded": aliases(confounding(runs)),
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
