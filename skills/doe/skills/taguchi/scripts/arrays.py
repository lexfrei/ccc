"""The Taguchi arrays, verified rather than trusted.

Every array below is checked for pairwise balance at import time: for each
pair of columns, every level combination appears equally often. A transposed
digit — the failure mode a hand-copied table has — raises on import instead
of quietly destroying the balance the whole main-effects analysis rests on.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from itertools import combinations
from typing import Final, NamedTuple

Table = list[list[int]]


class Imbalance(NamedTuple):
    """A column pair and how often each level combination occurs in it."""

    first: int
    second: int
    seen: dict[tuple[int, int], int]


ARRAYS: Final[dict[str, str]] = {
    "L4": """
        1 1 1
        1 2 2
        2 1 2
        2 2 1
    """,
    "L8": """
        1 1 1 1 1 1 1
        1 1 1 2 2 2 2
        1 2 2 1 1 2 2
        1 2 2 2 2 1 1
        2 1 2 1 2 1 2
        2 1 2 2 1 2 1
        2 2 1 1 2 2 1
        2 2 1 2 1 1 2
    """,
    "L9": """
        1 1 1 1
        1 2 2 2
        1 3 3 3
        2 1 2 3
        2 2 3 1
        2 3 1 2
        3 1 3 2
        3 2 1 3
        3 3 2 1
    """,
    "L12": """
        1 1 1 1 1 1 1 1 1 1 1
        1 1 1 1 1 2 2 2 2 2 2
        1 1 2 2 2 1 1 1 2 2 2
        1 2 1 2 2 1 2 2 1 1 2
        1 2 2 1 2 2 1 2 1 2 1
        1 2 2 2 1 2 2 1 2 1 1
        2 1 2 2 1 1 2 2 1 2 1
        2 1 2 1 2 2 2 1 1 1 2
        2 1 1 2 2 2 1 2 2 1 1
        2 2 2 1 1 1 1 2 2 1 2
        2 2 1 2 1 2 1 1 1 2 2
        2 2 1 1 2 1 2 1 2 2 1
    """,
    "L18": """
        1 1 1 1 1 1 1 1
        1 1 2 2 2 2 2 2
        1 1 3 3 3 3 3 3
        1 2 1 1 2 2 3 3
        1 2 2 2 3 3 1 1
        1 2 3 3 1 1 2 2
        1 3 1 2 1 3 2 3
        1 3 2 3 2 1 3 1
        1 3 3 1 3 2 1 2
        2 1 1 3 3 2 2 1
        2 1 2 1 1 3 3 2
        2 1 3 2 2 1 1 3
        2 2 1 2 3 1 3 2
        2 2 2 3 1 2 1 3
        2 2 3 1 2 3 2 1
        2 3 1 3 2 3 1 2
        2 3 2 1 3 1 2 3
        2 3 3 2 1 2 3 1
    """,
}


def parse(text: str) -> Table:
    return [[int(x) for x in line.split()] for line in text.strip().splitlines()]


def levels_per_column(rows: Table) -> list[int]:
    return [len({row[c] for row in rows}) for c in range(len(rows[0]))]


def imbalance(rows: Table) -> list[Imbalance]:
    """Column pairs whose level combinations are not equally frequent."""
    bad: list[Imbalance] = []
    n = len(rows)
    for i, j in combinations(range(len(rows[0])), 2):
        seen = Counter((row[i], row[j]) for row in rows)
        li = len({row[i] for row in rows})
        lj = len({row[j] for row in rows})
        expected = n / (li * lj)
        if len(seen) != li * lj or any(v != expected for v in seen.values()):
            bad.append(Imbalance(i, j, dict(seen)))
    return bad


def verified(arrays: Mapping[str, str]) -> dict[str, Table]:
    tables = {name: parse(text) for name, text in arrays.items()}
    for name, rows in tables.items():
        bad = imbalance(rows)
        if bad:
            raise AssertionError(f"{name} is not pairwise balanced: {bad[:3]}")
    return tables


TABLES: Final[dict[str, Table]] = verified(ARRAYS)
