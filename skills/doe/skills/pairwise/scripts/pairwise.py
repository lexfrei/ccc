"""Greedy pairwise covering array generator with restarts and constraints.

Usage: pairwise.py "os=linux,macos" "node=18,20,22" "cache=cold,warm"
       pairwise.py "browser=chrome,firefox,safari" "os=linux,macos" \
           --exclude "browser=safari & os=linux"

Prints a markdown run sheet in which every reachable pair of factor levels
appears in at least one row. Deterministic: the same spec always yields the
same array. A single greedy pass overshoots the minimum by 10-30%, so the
generator runs it from several seeds and keeps the shortest array; the runs
it saves are the expensive thing here, the seeds cost milliseconds.

Rows that violate an --exclude constraint are never emitted, and pairs that
no legal row can contain are dropped from the target set instead of being
chased forever. The result is verified before printing; an uncovered
reachable pair is a crash, never a silent gap.
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import combinations
from typing import Final, NamedTuple

DEFAULT_RESTARTS: Final = 64

Factors = dict[str, list[str]]
Row = dict[str, str]
# Factor to level: a combination that cannot be run.
Clause = dict[str, str]


class Pair(NamedTuple):
    """Two factor levels in spec order, so one pair has one spelling."""

    first: str
    first_level: str
    second: str
    second_level: str


@dataclass(frozen=True)
class Options:
    factors: Factors
    forbidden: list[Clause]
    restarts: int
    as_json: bool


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
        if len(set(levels)) != len(levels):
            raise ValueError(f"duplicate level in factor: {arg!r}")
        factors[name] = levels
    if len(factors) < 2:
        raise ValueError("need at least 2 factors")
    return factors


def parse_excludes(args: Iterable[str], factors: Factors) -> list[Clause]:
    """Parse "a=1 & b=2" into {"a": "1", "b": "2"}."""
    forbidden: list[Clause] = []
    for arg in args:
        clause: Clause = {}
        for term in arg.split("&"):
            name, sep, level = term.partition("=")
            name, level = name.strip(), level.strip()
            if not sep or not name or not level:
                raise ValueError(f"exclude term needs factor=level: {term!r}")
            if name not in factors:
                raise ValueError(f"exclude names unknown factor: {name!r}")
            if level not in factors[name]:
                raise ValueError(f"exclude names unknown level: {name}={level!r}")
            if name in clause:
                raise ValueError(f"factor twice in one exclude: {name!r}")
            clause[name] = level
        if len(clause) < 2:
            raise ValueError(
                f"exclude needs 2+ terms: {arg!r} — a single forbidden level is "
                "not a constraint, drop the level from the factor instead"
            )
        forbidden.append(clause)
    return forbidden


def _pair_key(idx: Mapping[str, int], f1: str, v1: str, f2: str, v2: str) -> Pair:
    if idx[f1] > idx[f2]:
        f1, v1, f2, v2 = f2, v2, f1, v1
    return Pair(f1, v1, f2, v2)


def _all_pairs(factors: Factors, idx: Mapping[str, int]) -> set[Pair]:
    pairs: set[Pair] = set()
    for a, b in combinations(factors, 2):
        for va in factors[a]:
            for vb in factors[b]:
                pairs.add(_pair_key(idx, a, va, b, vb))
    return pairs


def _row_pairs(row: Row, idx: Mapping[str, int]) -> set[Pair]:
    return {_pair_key(idx, a, row[a], b, row[b]) for a, b in combinations(row, 2)}


def _violates(assignment: Row, forbidden: Sequence[Clause]) -> bool:
    return any(
        all(assignment.get(name) == level for name, level in clause.items()) for clause in forbidden
    )


def _complete(
    assignment: Row, factors: Factors, order: Sequence[str], forbidden: Sequence[Clause]
) -> Row | None:
    """Extend a partial row to a full legal one, or return None if impossible."""
    if _violates(assignment, forbidden):
        return None
    rest = [name for name in order if name not in assignment]
    if not rest:
        return dict(assignment)
    name, rest = rest[0], rest[1:]
    for level in factors[name]:
        candidate = {**assignment, name: level}
        filled = _complete(candidate, factors, [name, *rest], forbidden)
        if filled is not None:
            return filled
    return None


def _reachable_pairs(
    factors: Factors, idx: Mapping[str, int], forbidden: Sequence[Clause]
) -> set[Pair]:
    order = list(factors)
    return {
        pair
        for pair in _all_pairs(factors, idx)
        if _complete(
            {pair.first: pair.first_level, pair.second: pair.second_level},
            factors,
            order,
            forbidden,
        )
        is not None
    }


def _greedy(
    factors: Factors,
    idx: Mapping[str, int],
    targets: set[Pair],
    forbidden: Sequence[Clause],
    seed: int,
) -> list[Row]:
    rnd = random.Random(seed)
    order = sorted(factors, key=lambda n: (-len(factors[n]), idx[n]))
    if seed % 2:
        rnd.shuffle(order)
    uncovered = set(targets)
    rows: list[Row] = []
    while uncovered:
        # Seeding from an uncovered pair guarantees progress every row;
        # a purely greedy row can come out fully covered and loop forever.
        start = rnd.choice(sorted(uncovered))
        row: Row = {start.first: start.first_level, start.second: start.second_level}
        for name in order:
            if name not in row:
                row[name] = _best_level(name, row, factors, idx, order, forbidden, uncovered)
        uncovered -= _row_pairs(row, idx)
        rows.append({name: row[name] for name in factors})
    return rows


def _best_level(
    name: str,
    row: Row,
    factors: Factors,
    idx: Mapping[str, int],
    order: Sequence[str],
    forbidden: Sequence[Clause],
    uncovered: set[Pair],
) -> str:
    """Pick the level that leaves the row legal and covers the most new pairs."""
    legal = [
        level
        for level in factors[name]
        if _complete({**row, name: level}, factors, order, forbidden) is not None
    ]
    return max(
        legal,
        key=lambda level: sum(
            1
            for other, value in row.items()
            if _pair_key(idx, name, level, other, value) in uncovered
        ),
    )


def generate(
    factors: Factors, forbidden: Sequence[Clause] = (), restarts: int = DEFAULT_RESTARTS
) -> list[Row]:
    idx = {name: i for i, name in enumerate(factors)}
    targets = _reachable_pairs(factors, idx, forbidden)
    if not targets:
        raise ValueError("constraints leave no runnable combination")
    return min(
        (_greedy(factors, idx, targets, forbidden, seed) for seed in range(restarts)),
        key=len,
    )


def verify(
    rows: Iterable[Row], factors: Factors, forbidden: Sequence[Clause] = ()
) -> list[str | Pair]:
    """Reachable pairs no row covers, plus any row a constraint forbids."""
    idx = {name: i for i, name in enumerate(factors)}
    missing = _reachable_pairs(factors, idx, forbidden)
    illegal: list[str] = []
    for i, row in enumerate(rows, 1):
        if _violates(row, forbidden):
            illegal.append(f"row {i} violates an exclude: {row}")
        missing -= _row_pairs(row, idx)
    return [*illegal, *sorted(missing)]


def _cell(value: str) -> str:
    """Text that stays inside its table cell."""
    return " ".join(value.splitlines()).replace("\\", "\\\\").replace("|", "\\|")


def render(rows: Sequence[Row], factors: Factors, forbidden: Sequence[Clause] = ()) -> str:
    names = list(factors)
    full = 1
    for levels in factors.values():
        full *= len(levels)
    out = [
        "| Run | " + " | ".join(_cell(n) for n in names) + " | Result |",
        "| --- | " + " | ".join("---" for _ in names) + " | --- |",
    ]
    for i, row in enumerate(rows, 1):
        out.append(f"| {i} | " + " | ".join(_cell(row[n]) for n in names) + " | |")
    note = " (before constraints)" if forbidden else ""
    out.append(f"\n{len(rows)} runs, all reachable pairs covered (full factorial: {full}{note})")
    return "\n".join(out)


def parse_options(argv: Sequence[str]) -> Options:
    parser = argparse.ArgumentParser(description="Generate a pairwise covering array run sheet.")
    parser.add_argument("spec", nargs="+", metavar="factor=l1,l2,...")
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar='"a=1 & b=2"',
        help="a combination that cannot be run; repeatable",
    )
    parser.add_argument(
        "--restarts",
        type=int,
        default=DEFAULT_RESTARTS,
        help=f"greedy restarts, shortest array wins (default {DEFAULT_RESTARTS})",
    )
    parser.add_argument("--json", action="store_true", help="emit rows as JSON")
    opts = parser.parse_args(argv)

    if opts.restarts < 1:
        raise ValueError("--restarts is passes of the search: 1 or more")
    factors = parse_spec(opts.spec)
    return Options(
        factors=factors,
        forbidden=parse_excludes(opts.exclude, factors),
        restarts=opts.restarts,
        as_json=opts.json,
    )


def main(argv: Sequence[str]) -> None:
    opts = parse_options(argv)
    rows = generate(opts.factors, opts.forbidden, opts.restarts)
    problems = verify(rows, opts.factors, opts.forbidden)
    if problems:
        raise AssertionError(f"generator bug: {problems}")
    if opts.as_json:
        print(json.dumps({"factors": opts.factors, "runs": rows}, indent=2))
    else:
        print(render(rows, opts.factors, opts.forbidden))


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (ValueError, AssertionError) as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(2) from None
    except RecursionError:
        print("error: too many factors for the search, split the spec", file=sys.stderr)
        raise SystemExit(2) from None
