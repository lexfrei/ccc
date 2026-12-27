# doe

Design-of-experiments skills for cutting debugging and tuning iterations. Four methods ship today, each behind its own auto-triggering skill: `taguchi` (balanced orthogonal arrays, factor ranking), `pairwise` (covering arrays for arbitrary level mixes), `shrink` (group testing for single-culprit hunts), and `tune` (S/N-ratio knob optimization). The skills route to each other: the taguchi gate hands boolean single-culprit hunts to shrink, odd level counts to pairwise, and optimization to tune.

## Installation

```bash
/plugin marketplace add lexfrei/ccc
/plugin install doe@claude-code-companions
```

### Upgrading from taguchi

This plugin was previously published as `taguchi`. The marketplace renames map migrates an installed copy automatically on Claude Code v2.1.193 or later; on older versions run `/plugin install doe@claude-code-companions` once. The skill invocation changed from `/taguchi:taguchi` to `/doe:taguchi`.

## Skills

### taguchi

Plan a minimal set of debugging or testing runs with Taguchi orthogonal arrays. An orthogonal array covers every pair of factor levels in a handful of runs — 11 binary factors take 12 runs instead of 2048 — so any behavior driven by one factor or a two-factor interaction is guaranteed to appear in at least one run.

Invoked automatically when a debugging, tuning, or repro plan involves three or more independent candidate factors and each run is expensive (slow build, CI round-trip, flaky repro, hardware cycle). Also on explicit ask: `/doe:taguchi`, "orthogonal array", "design of experiments", "reduce iterations".

The workflow:

1. **Gate** — checks the problem actually fits: 3+ factors, expensive runs, independently settable levels, and an array meaningfully cheaper than the factorial (below ~3x, just run the factorial). Single factor → bisection; cheap runs → full factorial; more than ~11 factors → shrink the list first.
2. **Factors and levels** — every factor forced to 2 or 3 discrete levels; observable-but-unsettable factors are recorded as covariates and checked at analysis time.
3. **Array selection** — smallest of L4, L8, L9, L12, L18 that fits; dummy-treatment trick for mixed 2/3-level factor sets. `scripts/design.py` does the picking, the column assignment and the dummy treatment; `scripts/arrays.py` re-verifies every table's pairwise balance at import, so a corrupted array raises instead of loading.
4. **Run sheet** — the plan rendered with concrete values, two mandatory baseline runs (known-good must pass, known-bad must fail) before the array is spent, plus repetition sizing and run-order rules for flaky bugs and drifting environments. `scripts/experiment.py` keeps the whole thing in `.doe/<slug>.json` — hypothesis, column assignment, baselines, per-row results, covariates — so an array that takes two days and three sessions is resumed, not restarted. `scripts/run.py` executes the sheet when a run is a command: exit code or a `--metric` regex as the outcome, whole-array sweeps for repeats, `--randomize` against drift, every result written to the journal as it lands and each run's output kept under `.doe/<slug>-logs/`.
5. **Outcome recording** — one outcome per run, numeric preferred over binary (a continuous response discriminates in a single pass, binary pays the repetition tax), covariates logged alongside.
6. **Main-effects analysis** — `scripts/analyze.py` reads the finished sheet as CSV (`experiment.py csv <slug>` emits it): level means, ranking by effect size, noise floor from repeats, a permutation p per factor, the odds that a clean split is coincidence, covariate balance, and the two early exits (nothing failed / everything failed).
7. **Confirmation runs** — an accusation run and an acquittal run before any root-cause claim.
8. **Interaction fallback** — full factorial on the top-2 suspects when main effects are confounded.

### pairwise

Covering arrays for factors whose level counts fit none of the fixed taguchi shapes — a 4-level factor, a 5-value enum, uneven mixes like 4×3×2×2. A bundled deterministic generator (`skills/pairwise/scripts/pairwise.py`, stdlib-only, self-verifying) emits a near-minimal run sheet in which every pair of factor levels appears at least once. It restarts the greedy search from several fixed seeds and keeps the shortest array (3^4 takes 9 runs instead of 12, 2^11 takes 8 instead of 12), and `--exclude "browser=safari & os=linux"` keeps combinations that cannot be run out of the sheet without tearing a hole in the coverage, so anything driven by one factor or a two-factor interaction is guaranteed to fire. Covering arrays are not balanced, so the analysis works from failure patterns (levels constant across failing rows) instead of level means, and hands shortlisted suspects back to `taguchi` for balanced ranking.

### shrink

Group testing and delta debugging for the "which of these 30 toggles breaks it" shape: an expected single culprit (or small set) among many boolean suspects. Split-half finds one culprit in log2 n to 2·log2 n runs; the ddmin scheme handles multiple culprits; mandatory baseline runs (all-innocent must pass, all-suspect must fail) catch a wrong suspect list before the search starts. For flaky bugs the skill treats pass and fail asymmetrically — a fail is certain, a pass needs repeats before it can steer the search.

### tune

The taguchi machinery pointed at optimization: pick values for several interacting knobs (limits, timeouts, pool sizes) in one designed experiment instead of one-knob-at-a-time sweeps. Prefers 3-level knobs to capture curvature, computes Taguchi S/N ratios per goal (minimize, maximize, hit-a-target) through the same `analyze.py`, picks each knob's best level column-wise, and requires a confirmation run of the predicted optimum — with a top-2 factorial (or fold-over, on 2-level arrays only) when interactions break additivity, and zoom rounds for continuous knobs.

## Behaviour changes in 2.5.0

Running a sheet (`run.py`):

- `--dry-run` writes nothing. Together with `--redo` it used to erase the recorded results.
- `--only` runs the missing repeats of the named rows and keeps what is recorded. It used to erase those rows; `--only 3 --redo` still does.
- With `--timeout` a command runs in a session of its own, and a timeout, Ctrl-C, SIGTERM, SIGHUP or SIGQUIT also ends the processes it started, while `kill -9` on `run.py` leaves them running. This needs a POSIX system such as Linux or macOS. Such a command has no terminal, so it cannot ask for a password.
- The command template, the `--metric` regex and, without `--shell`, the program are checked before anything runs or is cleared, so a typo with `--redo` no longer costs the recorded results. A field in the template is a factor name and nothing else.
- A timed-out run is recorded as a fail, with `--metric` as well, and no longer ends the sweep with a traceback.
- Output that is not valid text is accepted, stdout and stderr no longer run together into one number, and a measurement is recorded without rounding it to six digits.
- A `--metric` capture that is empty, `nan` or infinite is refused with the run it came from, and so are `--repeats` below 1 and a `--timeout` of 0, below it, or above 2,000,000 seconds. A row named twice in `--only` runs once per sweep.

The journal (`experiment.py`):

- A damaged journal is refused with its path and the reason.
- Saving replaces the file in one step, so an interrupted save keeps the previous version.
- Blank outcomes, baselines and covariates are refused, a contradicting baseline is noticed in any pass/fail word the analysis knows, except `0` and `1`, which may be measurements, and pipes and line breaks no longer break the printed table.

The analysis (`analyze.py`):

- The byte order mark and empty trailing columns of a spreadsheet export are ignored. Repeated column names and values outside the named columns are refused.
- `nan` and infinite outcomes and goals are refused, and an S/N ratio that is undefined says why. That includes repeats that are all equal under `--goal target`: three runs of 12.3 used to score about 315 dB because of a rounding error.
- The permutation p no longer depends on the unit of the outcome. This changes p for outcomes around 1e-12 and smaller, and for some outcomes in the thousands and above, more often on Python before 3.12.
- A column with a single value and a covariate with no spread are no longer accused, runs keep their numbers when others measured nothing, and the noise floor is no longer compared with deltas in dB.
- In a sheet with a `result` column, names such as `time_limit` or `latency` are factors. They used to be read as further outcomes. A sheet exported earlier needs no changes.
- When the array is too small for any effect to get below p 0.2, as an L4 is, the factors are no longer called free to set. The report says that the runs are too few and what would help. A factor of which only one level was measured is no longer called free either.
- `minimize` and `maximize` refuse negative outcomes, whose sign they would lose.
- Values below 0.1 keep four significant digits, a delta that rounding alone can produce prints as 0, and repeats are shown as recorded. Only the printed digits change, not the calculation.
- Exact ties no longer depend on the unit of the outcome: tied factors are ranked in the order of the columns, of tied levels the report recommends the lowest number, or the first in the sheet for levels that are not numbers, a target equal to the lowest or highest measured mean is inside the range, and a covariate at exactly half of the largest delta is reported. The recommended level can differ from an earlier report where two levels tie.
- A run with some failed repeats is described as such. It is still left out of the level means.

Planning (`design.py` and `pairwise.py`):

- For 21 of the 41 factor mixes that fit an array, the same `design.py` command prints a different sheet: the columns are now chosen so that as few groups of three as possible have one factor settled by the other two. Four 2-level factors are one such mix. `experiment.py new` designs the same sheets. An experiment already in the journal keeps its rows and can be finished and analyzed by them; do not fill a new sheet with its results, because the rows are different runs.
- Under the sheet, `design.py` says which effects cannot be told apart from an interaction and what to do about it; `--json` has them as `confounded`. A sheet with nothing confounded has no such note.
- An empty level, as in `opt=,a,b`, is refused instead of dropped. One trailing comma is still fine.
- `design.py` refuses a factor named `run` or `result`, because the results CSV uses those names itself.
- `--restarts` below 1 is refused by `pairwise.py`.

## Tests

The scripts need Python 3.9 or later and only its standard library. The tests need no runner; from this directory:

```bash
for t in skills/*/scripts/test_*.py; do (cd "$(dirname "$t")" && python3 "$(basename "$t")"); done
```

`test_design.py` also pins the arrays printed in `taguchi/SKILL.md` to the ones `arrays.py` uses, so the prompt and the code cannot drift apart.

Type checks and linting, from the same directory. The two script directories are separate import roots, so mypy takes them one at a time:

```bash
uvx mypy --strict skills/pairwise/scripts/*.py
uvx mypy --strict skills/taguchi/scripts/*.py
uvx ruff check --isolated --line-length 100 --select E,F,W,I,B,UP,SIM,RUF,ANN skills
uvx ruff format --isolated --line-length 100 --check skills
```

## Extending

To add a larger array (L16, L27, ...), put it in `skills/taguchi/scripts/arrays.py`: the balance check runs at import, so an unbalanced table fails immediately rather than after a wasted experiment. Then add it to `CANDIDATES` in `design.py` and to the tables in `taguchi/SKILL.md` — the test that compares the two will tell you if you forgot one. Never trust a table pasted from memory or from an unverified web page.

New methods belong here as sibling skills under `skills/`, each with its own SKILL.md and a section in this README. A skill that needs real computation ships it as a tested stdlib-only script next to the prompt (see `pairwise` for the pattern), never as shell embedded in the prompt — and that includes arithmetic the model would otherwise do in its head: level means, decibels, run counts.
