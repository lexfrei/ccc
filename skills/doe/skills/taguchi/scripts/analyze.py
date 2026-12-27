"""Main-effects analysis of a finished run sheet: level means, deltas, S/N.

Usage: analyze.py results.csv
       analyze.py results.csv --goal minimize
       analyze.py results.csv --goal target=200 --covariate region

The CSV carries one row per run: the factor columns from the run sheet, one
or more outcome columns (`result`, or `result_1..n` / `y1..n` for repeats),
and any covariate columns. Outcomes may be numeric or binary
(pass/fail, ok/bad, 0/1, true/false). A sheet is binary when every recorded
outcome is one of those words; `0`/`1` are `false`/`true` spelled as digits, so
`0` is a failure and `1` is a pass in both spellings of the same experiment.

The arithmetic here is the part a model should not do in its head: level
means over the whole array, the noise floor between repeats, S/N ratios in
decibels, and the odds that a clean-looking split is coincidence.
"""

from __future__ import annotations

import argparse
import csv
import io
import locale
import math
import random
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from decimal import Decimal
from fractions import Fraction
from itertools import product
from typing import Final, Literal, NamedTuple, TypeVar

FAIL_WORDS: Final = {"fail", "failed", "bad", "broken", "red", "no", "false", "0"}
PASS_WORDS: Final = {"pass", "passed", "ok", "good", "green", "yes", "true", "1"}
BINARY_WORDS: Final = FAIL_WORDS | PASS_WORDS
# What `experiment.py csv` and the run sheets call the outcome.
RESULT_COLUMN: Final = re.compile(r"result_?[0-9]*", re.IGNORECASE)
RUN_COLUMN: Final = "run"
# Tried only in a sheet without a result column.
OUTCOME_HINTS: Final = ("result", "outcome", "y", "value", "latency", "time", "duration")
COVARIATE_PREFIX: Final = "cov_"

Row = dict[str, str]
# Failure flags or measurements; None marks a run that measured nothing.
Repeats = list["float | None"]
OutcomeType = Literal["auto", "binary", "numeric"]


class Columns(NamedTuple):
    factors: list[str]
    outcomes: list[str]
    covariates: list[str]


class Effect(NamedTuple):
    delta: float
    factor: str
    means: dict[str, float]
    p_value: float


class Prediction(NamedTuple):
    miss: float
    mean: float
    levels: dict[str, str]


class Goal(NamedTuple):
    name: str | None
    target: float | None


class Arguments(argparse.Namespace):
    csv: str
    outcome: list[str]
    covariate: list[str]
    goal: str | None
    outcome_type: OutcomeType


def read_rows(path: str) -> list[Row]:
    """Data rows keyed by column name; cells missing from a short row are empty."""
    # A spreadsheet's "CSV UTF-8" starts with a byte order mark, which would
    # otherwise become part of the first column's name.
    with open(path, "rb") as handle:
        data = handle.read()
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        # `experiment.py csv > results.csv` writes in the encoding of the locale.
        try:
            text = data.decode(locale.getpreferredencoding(False))
        except UnicodeDecodeError as error:
            raise ValueError(f"{path} is not readable as text: {error}") from None
    try:
        reader = csv.reader(io.StringIO(text, newline=""))
        records = [[cell.strip() for cell in record] for record in reader if record]
    except csv.Error as error:
        raise ValueError(f"{path} is not readable as CSV: {error}") from None
    header, body = records[0] if records else [], records[1:]
    if not body:
        raise ValueError("no data rows in the CSV")
    names = [name for name in header if name]
    repeated = sorted({name for name in names if names.count(name) > 1})
    if repeated:
        raise ValueError(f"column named twice in the CSV: {', '.join(repeated)}")
    rows: list[Row] = []
    for number, record in enumerate(body, 1):
        for i, cell in enumerate(record):
            if cell and (i >= len(header) or not header[i]):
                raise ValueError(f"row {number} has a value outside the named columns: {cell!r}")
        cells = [*record, *[""] * (len(header) - len(record))]
        rows.append({name: cells[i] for i, name in enumerate(header) if name})
    return rows


def classify(columns: Sequence[str], outcomes: Sequence[str], covariates: Sequence[str]) -> Columns:
    """Split the header into factor, outcome and covariate columns.

    A `cov_` prefix marks a covariate — that is what `experiment.py csv`
    emits, because a column nobody could set is not a factor and ranking it
    as one invents a suspect the array never controlled. With a `result` column
    present, a name such as `time_limit` or `latency` is a factor like any other.
    """
    covariates = [
        *dict.fromkeys(covariates),
        *(c for c in columns if c.lower().startswith(COVARIATE_PREFIX) and c not in covariates),
    ]
    outcomes = (
        list(dict.fromkeys(outcomes))
        or [c for c in columns if RESULT_COLUMN.fullmatch(c)]
        or [c for c in columns if c.lower().split("_")[0].rstrip("0123456789") in OUTCOME_HINTS]
    )
    missing = [c for c in outcomes + covariates if c not in columns]
    if missing:
        raise ValueError(f"column not in the CSV: {', '.join(missing)}")
    if not outcomes:
        raise ValueError("no outcome column found — name it `result` or pass --outcome")
    numbering = next((c for c in columns if c.lower() == RUN_COLUMN), None)
    factors = [c for c in columns if c != numbering and c not in outcomes and c not in covariates]
    if not factors:
        raise ValueError("no factor columns left after removing outcomes")
    return Columns(factors, outcomes, covariates)


def to_number(text: str) -> float | None:
    """The number a cell spells; `nan` spells none."""
    try:
        number = float(text)
    except ValueError:
        return None
    return None if math.isnan(number) else number


def is_binary(rows: Sequence[Row], outcomes: Sequence[str], forced: OutcomeType = "auto") -> bool:
    """True when every recorded outcome is a pass/fail word.

    `forced` settles the one case the data cannot: a measurement that happens
    to take only the values 0 and 1 is indistinguishable from a pass/fail
    column, and reading it as one scores the zero as the failure.

    The test has to be the vocabulary, not "does the cell parse as a number":
    `0` and `1` are in that vocabulary, and reading them as measurements made
    the verdict come out inverted against the same experiment spelled
    pass/fail — 1 means pass, and a score of 1.0 means failed.
    """
    if forced != "auto":
        return forced == "binary"
    cells = [row[c] for row in rows for c in outcomes if row[c] != ""]
    return bool(cells) and all(v.lower() in BINARY_WORDS for v in cells)


def read_outcomes(row: Row, outcomes: Sequence[str], numeric: bool | None = None) -> Repeats | None:
    """Per-run repeats, as failure flags in binary mode and as numbers in
    numeric mode. In numeric mode a pass/fail word becomes None: the run
    produced no measurement, which is data about the levels, not a number."""
    raw = [row[c] for c in outcomes if row[c] != ""]
    if not raw:
        return None
    if numeric is None:
        numeric = not all(v.lower() in BINARY_WORDS for v in raw)
    values: Repeats = []
    for value in raw:
        word = value.lower()
        number = to_number(value)
        if not numeric:
            if word not in BINARY_WORDS:
                raise ValueError(f"outcome {value!r} is neither a number nor pass/fail")
            values.append(1.0 if word in FAIL_WORDS else 0.0)
        elif number is not None:
            if math.isinf(number):
                raise ValueError(f"outcome {value!r} is not a finite number")
            values.append(number)
        elif word in BINARY_WORDS:
            values.append(None)
        else:
            raise ValueError(f"outcome {value!r} is neither a number nor pass/fail")
    return values


def _cell(value: str) -> str:
    """Text that stays inside its table cell."""
    return " ".join(value.splitlines()).replace("\\", "\\\\").replace("|", "\\|")


def _num(value: float, tolerance: float = 0.0) -> str:
    """Fixed point, because 1.34e+08 is a mean nobody can act on.

    %g flips to an exponent once the value passes its precision, which is the
    range an RSS in bytes or a latency in microseconds lives in. Only genuinely
    huge or tiny values keep the exponent. A value below 0.1 gets four
    significant digits, and one within `tolerance` of zero is zero.
    """
    if same(value, 0, tolerance):
        return "0"
    if 1e-4 <= abs(value) < 0.1:
        return f"{value:.4g}"
    if value and not 1e-4 <= abs(value) < 1e12:
        return f"{value:.6g}"
    return f"{value:.4f}".rstrip("0").rstrip(".")


def _as_recorded(value: float) -> str:
    """Every digit of a repeat, without an exponent."""
    return format(Decimal(repr(value)).normalize(), "f")


def censored_report(
    rows: Sequence[Row], factors: Sequence[str], censored: Sequence[bool], partial: int
) -> list[str]:
    """Which levels the runs that produced no measurement are sitting on.

    `partial` of those runs did measure something in another repeat.
    """
    share = f"{sum(censored)} of {len(rows)} runs"
    lines = [
        f"**In {share} at least one repeat produced no measurement** — it failed, timed "
        f"out or was disqualified. {partial} of them measured something in another repeat, "
        "and those numbers are left out: averaging only the repeats that survived would "
        "make a level that fails look better than it is. A failure is data, not a gap: the "
        "levels these runs share are the ones driving it.\n"
        if partial
        else f"**{share} produced no measurement** — they failed, "
        "timed out or were disqualified. That is data, not a gap: the levels "
        "they share are the ones driving the failure.\n",
        "| Factor | failure rate per level | Δ | p |",
        "| --- | --- | --- | --- |",
    ]
    scores = [1.0 if flag else 0.0 for flag in censored]
    tolerance = rounding(scores)
    effects = measure_effects(rows, factors, scores, tolerance)
    for delta, factor, means, p_value in effects:
        cells = ", ".join(f"{_cell(lv)}: {_num(value)}" for lv, value in means.items())
        lines.append(f"| {_cell(factor)} | {cells} | {_num(delta, tolerance)} | {p_value:.3f} |")
    by_name = sorted(effects, reverse=True, key=lambda effect: effect.factor)
    ranked = descending(by_name, lambda effect: effect.delta, tolerance)
    lines.append("")
    lines.append(
        "Ranked by how strongly a level predicts failure: "
        + ", ".join(effect.factor for effect in ranked)
        + "."
    )
    lines.append(
        "The surviving rows are no longer a balanced array — dropping runs "
        "breaks exactly the property the level means rely on — so read what "
        "follows as a lead, and re-run a tightened array: pull the levels that "
        "fail out of the ranges (a zoom round), rather than averaging around "
        "the hole they left.\n"
    )
    return lines


def signal_to_noise(values: Sequence[float], goal: str) -> float:
    """Taguchi S/N in decibels; higher is better for every goal.

    The target ratio is nominal-the-best, mean over variance, and it is blind
    to the target value by construction: it scores stability alone. What a
    stated target is for is `steer_to_target` — step two of the answer.
    """
    n = len(values)
    if any(v and not 1e-150 < abs(v) < 1e150 for v in values):
        raise ValueError("S/N squares the outcomes, and these are too large or small for that")
    if goal in ("minimize", "maximize") and min(values) < 0:
        raise ValueError(
            f"{goal} S/N is undefined for a negative outcome, it squares the value and would "
            "rank it backwards — shift the scale, or use --goal target=VALUE"
        )
    if goal == "minimize":
        if not any(values):
            raise ValueError("minimize S/N is undefined for a run whose every outcome is zero")
        return -10 * math.log10(sum(v * v for v in values) / n) + 0.0  # no "-0.00"
    if goal == "maximize":
        if any(v == 0 for v in values):
            raise ValueError(
                "maximize S/N is undefined for a zero outcome, it averages 1/y² — shift the scale, "
                "or use --goal target=VALUE"
            )
        return -10 * math.log10(sum(1 / (v * v) for v in values) / n) + 0.0
    if goal == "target":
        if n < 2:
            raise ValueError(
                "target S/N needs 2+ repeats per run — it is a mean-over-variance "
                "ratio, and one measurement has no variance"
            )
        mean = sum(values) / n
        var = sum((v - mean) ** 2 for v in values) / (n - 1)
        if var == 0 or max(values) == min(values):
            raise ValueError("target S/N is undefined for zero variance in a run")
        if mean * mean == 0 or same(mean, 0, rounding(values)):
            raise ValueError("target S/N is undefined for a run whose mean is zero")
        return 10 * math.log10(mean * mean / var)
    raise ValueError(f"unknown goal: {goal}")


def level_means(rows: Sequence[Row], factor: str, scores: Sequence[float]) -> dict[str, float]:
    """Level means, kept in level order — numeric when the values are numbers."""
    per_level: defaultdict[str, list[float]] = defaultdict(list)
    for i, row in enumerate(rows):
        per_level[row[factor]].append(scores[i])
    keys = list(per_level)
    if all(to_number(k) is not None for k in keys):
        keys.sort(key=lambda k: (float(k), k))
    return {lv: sum(per_level[lv]) / len(per_level[lv]) for lv in keys}


T = TypeVar("T")

PERMUTATIONS: Final = 2000


def spread(means: Mapping[str, float]) -> float:
    return max(means.values()) - min(means.values())


# Adding n numbers and dividing errs by at most n / 2 * epsilon of the largest one
# (Higham, "Accuracy and Stability of Numerical Algorithms", section 4.2). Comparing
# two deltas takes four such means, 2 n epsilon. A predicted mean takes two for each
# factor and one more, at most 23 for the 11 columns of an L12, 11.5 n epsilon.
ROUNDING: Final = 16 * sys.float_info.epsilon


def rounding(values: Sequence[float]) -> float:
    """How far rounding alone can move what is computed from the means of these values."""
    return ROUNDING * len(values) * max(abs(value) for value in values)


def same(left: float, right: float, tolerance: float) -> bool:
    """Whether rounding alone can account for the difference."""
    return abs(left - right) <= tolerance


def exceeds(left: float, right: float, tolerance: float) -> bool:
    """Whether `left` is larger by more than rounding can account for."""
    return left - right > tolerance


def descending(items: Sequence[T], size: Callable[[T], float], tolerance: float) -> list[T]:
    """Largest first; items that only rounding tells apart keep their order."""
    order = sorted(range(len(items)), key=lambda i: size(items[i]), reverse=True)
    tied: list[list[int]] = []
    top = 0.0
    for i in order:
        if not tied or exceeds(top, size(items[i]), tolerance):
            top = size(items[i])
            tied.append([])
        tied[-1].append(i)
    return [items[i] for group in tied for i in sorted(group)]


# signal_to_noise refuses outcomes outside 1e-150 .. 1e150, so 20 * log10 of one
# stays within this. A change of unit moves every ratio by the same amount: a
# margin that followed the ratios themselves would depend on the unit.
DECIBEL_RANGE: Final = 3000.0


def decibel_rounding(per_run: Sequence[Sequence[float]], goal: str) -> float:
    """How far rounding alone can move what is computed from the S/N ratios of these runs.

    An error e relative to x moves 10 * log10(x) by 10 / ln(10) * e. The target
    ratio subtracts, so its error grows as the mean or the deviation gets small
    beside the repeats.
    """
    error = 0.0
    if goal == "target":
        for values in per_run:
            mean = sum(values) / len(values)
            deviation = math.sqrt(sum((v - mean) ** 2 for v in values) / (len(values) - 1))
            error = max(error, rounding(values) * (1 / abs(mean) + 1 / deviation))
    count = sum(len(values) for values in per_run)
    return ROUNDING * count * DECIBEL_RANGE + 10 / math.log(10) * error


def permutation_p(
    rows: Sequence[Row], factor: str, scores: Sequence[float], tolerance: float, seed: int = 0
) -> float:
    """How often a random relabelling beats the observed delta.

    The array is balanced, so shuffling the outcomes across runs is the exact
    null: any delta the shuffle reproduces was never evidence. Deterministic
    by seed, so two analyses of the same CSV agree. Deltas within `tolerance`
    of each other are equal: it comes from the repeats, because scores that
    cancel to zero no longer show how large their rounding errors are.
    """
    observed = spread(level_means(rows, factor, scores))
    rnd = random.Random(seed)
    pool = list(scores)
    hits = 0
    for _ in range(PERMUTATIONS):
        rnd.shuffle(pool)
        if not exceeds(observed, spread(level_means(rows, factor, pool)), tolerance):
            hits += 1
    return (hits + 1) / (PERMUTATIONS + 1)


def smallest_p(rows: Sequence[Row], factor: str) -> float:
    """The lowest permutation p this column can reach, whatever the outcomes.

    The largest delta puts the extreme outcomes on the two smallest levels.
    Relabellings that only swap levels of equal size, or shuffle runs inside or
    among the levels in between, give the same delta, so p cannot go below their
    share of all n! / (n1! n2! ...) relabellings.
    """
    sizes = sorted(Counter(row[factor] for row in rows).values())
    if len(sizes) < 2:
        return 1.0
    low, high, between = sizes[0], sizes[1], sizes[2:]
    alike = sizes.count(high)
    ties = alike * (alike - 1) if low == high else alike
    return ties * _arrangements(between) / _arrangements(sizes)


def _arrangements(sizes: Sequence[int]) -> int:
    return math.factorial(sum(sizes)) // math.prod(math.factorial(size) for size in sizes)


def flat_factors(rows: Sequence[Row], ranked: Sequence[Effect]) -> tuple[list[str], list[str]]:
    """Factors shown to be free to set, and notes on those the runs cannot judge."""
    flat: list[str] = []
    single: list[str] = []
    undecided: dict[str, float] = {}
    for effect in ranked:
        # At the cut-off itself the sampled p falls on either side of it by chance.
        lowest = smallest_p(rows, effect.factor)
        if len(effect.means) == 1:
            single.append(effect.factor)
        elif lowest >= FLAT_P:
            undecided[effect.factor] = lowest
        elif effect.p_value > FLAT_P:
            flat.append(effect.factor)
    notes: list[str] = []
    if single:
        notes.append(
            f"Only one level was measured of {', '.join(single)}, so there is nothing to "
            "compare it with: that is not a sign of being free to set."
        )
    if undecided:
        notes.append(
            f"Too few runs to tell a real effect from noise for {', '.join(undecided)}: in "
            f"{len(rows)} runs the smallest p such a column can reach is "
            f"{min(undecided.values()):.2f}, and it has to get below {FLAT_P}. None of them "
            "is shown to be free to set or to matter. Use a larger array, or run the array "
            "again and add those runs as further rows; more repeats of the same rows do not "
            "lower that p."
        )
    return flat, notes


def measure_effects(
    rows: Sequence[Row], factors: Sequence[str], scores: Sequence[float], tolerance: float
) -> list[Effect]:
    effects: list[Effect] = []
    for factor in factors:
        means = level_means(rows, factor, scores)
        effects.append(
            Effect(spread(means), factor, means, permutation_p(rows, factor, scores, tolerance))
        )
    return effects


def false_split_odds(rows: Sequence[Row], factors: Sequence[str], fired: int) -> Fraction | None:
    """Expected number of innocent factors showing a clean split by chance.

    With k failures spread at random over N balanced runs, one factor level
    holding all of them is a coincidence with probability
    L * C(N/L, k) / C(N, k). Summed over factors, that is how many clean
    splits to expect from noise alone.
    """
    n = len(rows)
    if not 0 < fired < n:
        return None
    expected = Fraction()
    for factor in factors:
        counts: defaultdict[str, int] = defaultdict(int)
        for row in rows:
            counts[row[factor]] += 1
        sizes = list(counts.values())
        if len(sizes) < 2:
            continue
        expected += sum(
            Fraction(math.comb(size, fired), math.comb(n, fired)) for size in sizes if size >= fired
        )
    return expected


FLAT_P: Final = 0.2
STEER_COMBOS: Final = 20000

NEXT_CONFIRMATION: Final = (
    "Next: run the predicted optimum as a confirmation. Matching or "
    "beating the best array row ends it; falling clearly short means "
    "additivity broke — run the full factorial on the two highest-Δ "
    "knobs, or re-centre the levels and zoom."
)


def best_level(means: Mapping[str, float], tolerance: float) -> str:
    return descending(list(means), lambda level: means[level], tolerance)[0]


def assignment(factors: Iterable[str], levels: Mapping[str, str]) -> str:
    return ", ".join(f"{factor}={levels[factor]}" for factor in factors)


def steer_to_target(
    rows: Sequence[Row],
    factors: Sequence[str],
    ranked: Sequence[Effect],
    per_run: Sequence[Sequence[float]],
    target: float,
    sn_tolerance: float,
) -> list[str]:
    """The two-step answer for a nominal-the-best goal.

    Step one sets every factor that moves S/N — stability — to its best level.
    Step two steers the mean onto the target with what is left, the factors
    whose S/N is flat: moving those costs no stability, which is the whole
    reason the steps run in that order (tune/SKILL.md step 5). The S/N ratio
    is blind to the target value, so this is where the number is read; ranking
    by S/N alone recommended a level five times off a stated target.
    """
    run_means = [sum(v) / len(v) for v in per_run]
    grand = sum(run_means) / len(run_means)
    mean_effects = {f: level_means(rows, f, run_means) for f in factors}
    best_sn = {effect.factor: best_level(effect.means, sn_tolerance) for effect in ranked}
    tolerance = rounding([target, *(value for values in per_run for value in values)])
    flat, notes = flat_factors(rows, ranked)
    flat = descending(flat, lambda f: spread(mean_effects[f]), tolerance)

    # Search the flat knobs exhaustively; an array holds few enough of them
    # that this is a handful of combinations, and the cap keeps a hand-written
    # CSV with many columns from turning it into a sweep.
    steering: list[str] = []
    combos = 1
    for factor in flat:
        if combos * len(mean_effects[factor]) > STEER_COMBOS:
            break
        steering.append(factor)
        combos *= len(mean_effects[factor])

    def predict(levels: Sequence[str]) -> Prediction:
        trial = {**best_sn, **{factor: levels[i] for i, factor in enumerate(steering)}}
        mean = grand + sum(mean_effects[factor][level] - grand for factor, level in trial.items())
        return Prediction(abs(mean - target), mean, trial)

    combinations = product(*(list(mean_effects[f]) for f in steering))
    predictions = [predict(levels) for levels in combinations]
    miss, predicted, choice = descending(predictions, lambda best: -best.miss, tolerance)[0]
    stable = [f for f in factors if f not in steering]
    lines = [
        f"Two-step answer for target={_num(target)} — stability first, mean second: "
        "a knob that steers the mean and moves S/N as well bakes the noise in.\n",
        "1. Stability: "
        + (assignment(stable, choice) if stable else "nothing — every factor is flat on S/N")
        + " — highest-S/N level of each.",
        "2. Steering: undecided — no knob is shown to be flat on S/N.\n"
        if notes and not steering
        else "2. Steering: "
        + (assignment(steering, choice) if steering else "no knob left")
        + f" — flat on S/N (p > {FLAT_P}), so these move the mean at no cost in "
        "stability; set to land on the target.\n",
        "Predicted optimum: "
        + assignment(factors, choice)
        + f" — predicted mean {_num(predicted, tolerance)} against a target of {_num(target)} "
        f"(miss {_num(miss, tolerance)}). It is usually not a row of the array — the array "
        "sampled, the analysis extrapolated.",
    ]
    lines.extend(notes)
    if not steering and not notes:
        lines.append(
            "Every factor moves S/N, so nothing steers the mean for free: the "
            "setting above is the stability optimum and the miss above is what "
            "it costs. Closing it means trading S/N for the target, or adding a "
            "knob that moves the mean without moving the variance."
        )
    low, high = min(run_means), max(run_means)
    if exceeds(low, target, tolerance) or exceeds(target, high, tolerance):
        lines.append(
            f"The target is outside the range this array measured "
            f"({_num(low)}..{_num(high)}), so the prediction extrapolates the "
            "additive model instead of interpolating it. Re-centre the levels "
            "around the target and run a zoom round."
        )
    return lines


def noise_floor(per_run: Sequence[Sequence[float]]) -> float | None:
    spreads = [max(v) - min(v) for v in per_run if len(v) > 1]
    return sum(spreads) / len(spreads) if spreads else None


def read_runs(rows: Sequence[Row], outcomes: Sequence[str], binary: bool) -> list[Repeats]:
    runs: list[Repeats] = []
    for i, row in enumerate(rows, 1):
        values = read_outcomes(row, outcomes, numeric=not binary)
        if values is None:
            raise ValueError(f"run {i} has no outcome recorded — finish the array")
        runs.append(values)
    return runs


def failure_summary(fired: int, n: int, goal: str | None) -> list[str]:
    lines = [f"Binary outcome: {fired} of {n} runs failed.\n"]
    if fired == 0:
        lines.append(
            "**Nothing failed anywhere in the array.** The array cannot rank "
            "what never happened. Either no listed factor drives the bug, the "
            "levels are not extreme enough, or the repro needs repeats "
            "(N >= ln(0.05)/ln(1-p)). Re-check the known-bad baseline before "
            "spending another array.\n"
        )
    elif fired == n:
        lines.append(
            "**Everything failed.** Either a factor outside the list drives "
            "the bug, or what you called the innocent level is not innocent. "
            "Re-check the known-good baseline before spending another array.\n"
        )
    if goal:
        lines.append(
            "`--goal` optimizes an S/N ratio over a measured number, and "
            "this sheet recorded pass/fail: the table below is failure rate "
            "per level — lower is better — and no optimum is predicted from "
            "it. Taking the best level off a failure-rate table recommends "
            "the level holding the failures, and on an all-passed or "
            "all-failed sheet there is nothing to recommend at all. Re-run "
            "with a numeric outcome (`run.py --metric ...`) to rank levels "
            "by how good they are rather than by how often they broke.\n"
        )
    return lines


def signal_table(
    numbers: Sequence[int], per_run: Sequence[Sequence[float]], scores: Sequence[float], goal: str
) -> list[str]:
    lines = [
        f"S/N ratio per run ({goal}, higher is better):\n",
        "| Run | repeats | S/N (dB) |",
        "| --- | --- | --- |",
    ]
    for i, values in enumerate(per_run):
        shown = ", ".join(_as_recorded(v) for v in values)
        lines.append(f"| {numbers[i]} | {shown} | {scores[i]:.2f} |")
    lines.append("")
    return lines


def noise_summary(per_run: Sequence[Sequence[float]], goal: str | None) -> str:
    floor = noise_floor(per_run)
    if floor is None:
        return (
            "No repeats recorded, so there is no noise floor to compare "
            "deltas against — a small delta may be pure measurement noise.\n"
        )
    return f"Noise floor: mean spread between repeats of the same run is {_num(floor)}. " + (
        "It is in the unit of the outcome and the deltas below are in dB, so judge them by p.\n"
        if goal
        else "A delta below that separates nothing.\n"
    )


def effects_table(effects: Sequence[Effect], unit: str, tolerance: float) -> list[str]:
    width = max(len(effect.means) for effect in effects)
    lines = [
        f"Main effects ({unit}):\n",
        "| Factor | " + " | ".join(f"level {i}" for i in range(1, width + 1)) + " | Δ | p |",
        "| --- | " + " | ".join("---" for _ in range(width + 2)) + " |",
    ]
    for delta, factor, means, p_value in effects:
        cells = [f"{_cell(lv)}: {_num(value)}" for lv, value in means.items()]
        cells += [""] * (width - len(cells))
        lines.append(
            f"| {_cell(factor)} | "
            + " | ".join(cells)
            + f" | {_num(delta, tolerance)} | {p_value:.3f} |"
        )
    lines.append("")
    expected_lucky = 0.05 * len(effects)
    lines.append(
        f"`p` is a permutation test: the share of random relabellings of the same "
        f"outcomes that produce a delta this large. With {len(effects)} factors, "
        f"about {expected_lucky:.1f} of them are expected to land under p=0.05 by "
        "luck alone, so a small p ranks suspects — it does not convict one.\n"
    )
    return lines


def split_report(
    rows: Sequence[Row], factors: Sequence[str], ranked: Sequence[Effect], fired: int
) -> list[str]:
    """Factors with one level holding every failure, and the odds of such luck."""
    lines: list[str] = []
    for effect in ranked:
        guilty = [level for level, rate in effect.means.items() if rate > 0]
        if len(guilty) == 1 and len(effect.means) > 1:
            lines.append(f"Clean split: every failure sits at **{effect.factor}={guilty[0]}**.")
    odds = false_split_odds(rows, factors, fired)
    if odds is not None and lines:
        lines.append(
            f"With {fired} failures over {len(rows)} runs and {len(factors)} "
            f"factors, chance alone produces about {float(odds):.2f} clean splits. "
            + (
                "That is comparable to what you are seeing — treat the split "
                "as a lead, not a verdict, and let the confirmation runs decide."
                if odds >= 0.5
                else "A coincidence at that rate is unlikely, but the "
                "confirmation runs still decide."
            )
        )
    lines.append("")
    return lines


def covariate_report(
    rows: Sequence[Row],
    covariate: str,
    scores: Sequence[float],
    biggest: float,
    tolerance: float,
) -> list[str]:
    groups: defaultdict[str, list[float]] = defaultdict(list)
    for i, row in enumerate(rows):
        groups[row[covariate]].append(scores[i])
    means = {k: sum(v) / len(v) for k, v in sorted(groups.items())}
    lines = [
        f"Covariate `{covariate}`: "
        + ", ".join(f"{k}={_num(v)}" for k, v in means.items())
        + f" (spread {_num(spread(means), tolerance)})."
    ]
    moved = spread(means)
    if exceeds(moved, 0, tolerance) and not exceeds(biggest * 0.5, moved, tolerance):
        lines.append(
            "  It tracks the outcome about as strongly as the ranked factors "
            "do — a hole in the balance the array guarantees only for assigned "
            "columns. Find a way to set it and rerun before believing any "
            "verdict."
        )
    return lines


def optimum_report(rows: Sequence[Row], ranked: Sequence[Effect], tolerance: float) -> list[str]:
    optimum = {effect.factor: best_level(effect.means, tolerance) for effect in ranked}
    lines = [
        "Predicted optimum: "
        + assignment(optimum, optimum)
        + ". It is usually not a row of the array — the array sampled, the "
        "analysis extrapolated."
    ]
    flat, notes = flat_factors(rows, ranked)
    lines.extend(notes)
    if flat:
        lines.append(
            f"Indistinguishable from noise (p > {FLAT_P}), so free to set by "
            "cost or convenience: " + ", ".join(flat) + "."
        )
    return lines


def analyze(
    rows: Sequence[Row],
    factors: Sequence[str],
    outcomes: Sequence[str],
    covariates: Sequence[str],
    goal: str | None,
    target: float | None,
    outcome_type: OutcomeType = "auto",
) -> str:
    if goal == "target" and target is None:
        raise ValueError("target mode steers onto a number — pass --goal target=VALUE")
    binary = is_binary(rows, outcomes, outcome_type)
    runs = read_runs(rows, outcomes, binary)
    censored = [any(value is None for value in values) for values in runs]
    numbers = [i for i, flag in enumerate(censored, 1) if not flag]
    lines: list[str] = []

    if any(censored):
        partial = sum(None in values and any(v is not None for v in values) for values in runs)
        lines.extend(censored_report(rows, factors, censored, partial))
        if sum(censored) > len(rows) - 4:
            lines.append(
                "Too few rows measured anything for a main-effects pass on the "
                "survivors. Tighten the levels and run the array again."
            )
            return "\n".join(lines)
        rows = [row for i, row in enumerate(rows) if not censored[i]]
        runs = [values for i, values in enumerate(runs) if not censored[i]]
    per_run = [[value for value in values if value is not None] for values in runs]

    if binary:
        unit = "failure rate"
        scores = [max(values) for values in per_run]
        fired = sum(1 for score in scores if score == 1.0)
        lines.extend(failure_summary(fired, len(rows), goal))
        goal = None
    else:
        if goal:
            unit = "S/N (dB)"
            scores = [signal_to_noise(values, goal) for values in per_run]
            lines.extend(signal_table(numbers, per_run, scores, goal))
        else:
            unit = "mean outcome"
            scores = [sum(values) / len(values) for values in per_run]
        lines.append(noise_summary(per_run, goal))

    repeats = [value for values in per_run for value in values]
    tolerance = decibel_rounding(per_run, goal) if goal else rounding(repeats)
    effects = measure_effects(rows, factors, scores, tolerance)
    lines.extend(effects_table(effects, unit, tolerance))
    ranked = descending(effects, lambda effect: effect.delta, tolerance)
    lines.append("Ranked by effect size: " + ", ".join(e.factor for e in ranked) + ".\n")

    if binary:
        lines.extend(split_report(rows, factors, ranked, fired))

    for covariate in covariates:
        biggest = max(e.delta for e in ranked)
        lines.extend(covariate_report(rows, covariate, scores, biggest, tolerance))
    if covariates:
        lines.append("")

    if goal == "target" and target is not None:
        lines.extend(steer_to_target(rows, factors, ranked, per_run, target, tolerance))
        lines.append(NEXT_CONFIRMATION)
    elif goal:
        lines.extend(optimum_report(rows, ranked, tolerance))
        lines.append(NEXT_CONFIRMATION)
    else:
        lines.append(
            "Next: the accusation run (suspect at its guilty level, everything "
            "else innocent — must fail) and the acquittal run (a failing "
            "configuration with the suspect moved to its innocent level — must "
            "pass). A main-effects table is a hypothesis, never a root cause."
        )
    return "\n".join(lines)


def parse_goal(text: str | None) -> Goal:
    name, _, value = (text or "").partition("=")
    if name == "target":
        target = to_number(value)
        if target is None or not math.isfinite(target):
            raise ValueError(
                f"target mode steers onto a number — pass --goal target=VALUE (got {text!r})"
            )
        return Goal("target", target)
    if text is not None and text not in ("minimize", "maximize"):
        raise ValueError(f"unknown goal: {text}")
    return Goal(text, None)


def main(argv: Sequence[str]) -> None:
    parser = argparse.ArgumentParser(
        description="Main-effects and S/N analysis of a Taguchi run sheet."
    )
    parser.add_argument("csv", help="results CSV, one row per run")
    parser.add_argument("--outcome", action="append", default=[], help="outcome column; repeatable")
    parser.add_argument(
        "--covariate", action="append", default=[], help="covariate column; repeatable"
    )
    parser.add_argument(
        "--goal",
        help="minimize | maximize | target=VALUE — switches the analysis to S/N",
    )
    parser.add_argument(
        "--outcome-type",
        choices=["auto", "binary", "numeric"],
        default="auto",
        help="auto reads 0/1 as pass/fail; force numeric for a measurement "
        "whose values happen to be only 0 and 1",
    )
    opts = parser.parse_args(argv, namespace=Arguments())

    goal = parse_goal(opts.goal)
    rows = read_rows(opts.csv)
    columns = classify(list(rows[0]), opts.outcome, opts.covariate)
    print(analyze(rows, *columns, goal.name, goal.target, opts.outcome_type))


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (ValueError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(2) from None
