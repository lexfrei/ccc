"""Execute a designed run sheet and fill the journal in as results land.

Usage:
  run.py flaky-lockfile --cmd 'make test OS={os} NODE={node} CACHE={cache}'
  run.py latency --cmd './bench --pool {pool} --batch {batch}' \
      --metric 'p95=([0-9.]+)' --repeats 3 --randomize

When a run is a command rather than a human errand, the array is one
invocation instead of 8-18 manual round-trips. Each result is written to the
journal the moment it lands, so a crash, a timeout or a Ctrl-C costs the
current run and nothing before it.

Repeats sweep the whole array, not one row at a time — that is what keeps the
repetition count balanced across levels, and it is why a drifting environment
does not masquerade as a factor effect. Without --metric the exit code is the
outcome (0 = pass); with it, the first capture group of the regex is read from
the output as a number.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import math
import os
import random
import re
import shlex
import shutil
import signal
import string
import subprocess
import sys
from collections.abc import Iterable, Iterator, Mapping, Sequence
from typing import Final, Literal, NamedTuple

import experiment

# The wait underneath takes milliseconds in a 32-bit int.
MAX_TIMEOUT_SECONDS: Final = 2_000_000


class Outcome(NamedTuple):
    """Exit code, None after a timeout, and everything the command printed."""

    code: int | None
    output: str


class Arguments(argparse.Namespace):
    slug: str
    cmd: str
    store: str
    repeats: int | None
    metric: str | None
    metric_missing: Literal["error", "fail"]
    randomize: bool
    seed: int | None
    timeout: float | None
    shell: bool
    only: list[int] | None
    redo: bool
    dry_run: bool


class FactorFormatter(string.Formatter):
    """str.format whose whole field name is a factor, with no attribute or index access."""

    def get_field(
        self, field_name: str, args: Sequence[object], kwargs: Mapping[str, object]
    ) -> tuple[object, str]:
        return kwargs[field_name], field_name


def substitute(template: str, values: Mapping[str, str], use_shell: bool) -> str:
    quoted = {name: value if use_shell else shlex.quote(value) for name, value in values.items()}
    try:
        command = FactorFormatter().vformat(template, (), quoted)
    except KeyError as missing:
        raise ValueError(
            f"--cmd references {missing} but the factors are: " + ", ".join(values)
        ) from None
    if not (command.strip() if use_shell else shlex.split(command)):
        raise ValueError("--cmd is empty")
    return command


def check_programs(commands: Iterable[str]) -> None:
    """Refuse a command that cannot start, while the recorded results still stand."""
    for command in commands:
        program = shlex.split(command)[0]
        if shutil.which(program) is None:
            found = os.path.dirname(program) and os.path.exists(program)
            code = errno.EACCES if found else errno.ENOENT
            raise OSError(code, os.strerror(code), program)


def check_metric(pattern: str) -> None:
    try:
        re.compile(pattern)
    except re.error as error:
        raise ValueError(f"--metric is not a valid regex: {error}") from None


def extract(pattern: str, text: str) -> float | None:
    match = re.search(pattern, text)
    if not match:
        return None
    group: str | None = match.group(1) if match.groups() else match.group(0)
    if group is None:
        raise ValueError("--metric matched, but its first group captured nothing")
    try:
        value = float(group)
    except ValueError:
        raise ValueError(f"--metric captured {group!r}, which is not a number") from None
    if not math.isfinite(value):
        raise ValueError(f"--metric captured {group!r}, which is not a finite number")
    return value


def _text(stream: str | bytes | None) -> str:
    """What a killed command left in one stream: bytes on POSIX even in text mode."""
    return stream.decode(errors="replace") if isinstance(stream, bytes) else stream or ""


def _join(stdout: str, stderr: str) -> str:
    """Both streams, never fused into one line: `12` and `34` are not `1234`."""
    fused = stdout and stderr and not stdout.endswith("\n")
    return f"{stdout}\n{stderr}" if fused else stdout + stderr


def _kill_group(leader: int) -> None:
    # EPERM is macOS's answer when only zombies are left in the group.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(leader, signal.SIGKILL)


@contextlib.contextmanager
def _signals_raise() -> Iterator[None]:
    """Make SIGTERM, SIGHUP and SIGQUIT unwind this process before they end it.

    The command is outside the group such a signal goes to. One that is
    ignored, as SIGHUP is under nohup, stays ignored.
    """

    def leave(number: int, _: object) -> None:
        raise SystemExit(128 + number)

    fatal = (signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)
    before = {n: signal.getsignal(n) for n in fatal if signal.getsignal(n) != signal.SIG_IGN}
    for number in before:
        signal.signal(number, leave)
    try:
        yield
    finally:
        for number, handler in before.items():
            signal.signal(number, handler)


def run_limited(
    command: str | list[str], use_shell: bool, timeout: float
) -> subprocess.CompletedProcess[str]:
    """subprocess.run whose timeout, Ctrl-C or SIGTERM also ends what the command started.

    A child left running would load the machine under the next measurements.
    """
    with (
        _signals_raise(),
        subprocess.Popen(
            command,
            shell=use_shell,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            start_new_session=True,
        ) as process,
    ):
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except BaseException:
            _kill_group(process.pid)
            raise
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def execute(command: str, use_shell: bool, timeout: float | None, log_path: str | None) -> Outcome:
    code: int | None
    try:
        argv = command if use_shell else shlex.split(command)
        if timeout is None:
            completed = subprocess.run(
                argv, shell=use_shell, capture_output=True, text=True, errors="replace"
            )
        else:
            completed = run_limited(argv, use_shell, timeout)
        output = _join(completed.stdout, completed.stderr)
        code = completed.returncode
    except subprocess.TimeoutExpired as expired:
        partial = _join(_text(expired.stdout), _text(expired.stderr))
        output = f"{partial}\n[timed out after {timeout}s]"
        code = None
    if log_path:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        with open(log_path, "w", errors="replace") as handle:
            handle.write(f"$ {command}\n\n{output}")
    return Outcome(code, output)


def pending(
    state: experiment.State, only: Sequence[int] | None, redo: bool, repeats: int | None = None
) -> list[int]:
    runs = [run["run"] for run in state["runs"]]
    if only:
        unknown = [i for i in only if i not in runs]
        if unknown:
            raise ValueError(f"run(s) not in this array: {unknown}")
        runs = list(dict.fromkeys(only))
    if redo:
        return runs
    owing = experiment.outstanding(state, repeats)
    return [index for index in runs if index in owing]


def _shortest(value: float) -> str:
    """The shortest spelling that reads back as the same number."""
    short = f"{value:g}"
    return short if float(short) == value else repr(value).removesuffix(".0")


def measure(opts: Arguments, command: str, label: str, log_path: str) -> str:
    """Execute one run and reduce it to the outcome the journal keeps."""
    code, output = execute(command, opts.shell, opts.timeout, log_path)
    # The output of a killed run is partial, so a number in it measured nothing.
    if code is None:
        return "fail"
    if not opts.metric:
        return "pass" if code == 0 else "fail"
    try:
        value = extract(opts.metric, output)
    except ValueError as error:
        raise ValueError(f"{label}: {error} — see {log_path}") from None
    if value is not None:
        return _shortest(value)
    if opts.metric_missing == "error":
        raise ValueError(
            f"{label}: --metric matched nothing in the output — see "
            f"{log_path}. A run that legitimately produces no "
            "measurement is data: pass --metric-missing fail."
        )
    return "fail"


def parse_arguments(argv: Sequence[str]) -> Arguments:
    parser = argparse.ArgumentParser(description="Run a designed sheet.")
    parser.add_argument("slug")
    parser.add_argument("--cmd", required=True, help="command template, {factor} substituted")
    parser.add_argument("--store", default=experiment.STORE)
    parser.add_argument("--repeats", type=int, help="sweeps of the whole array")
    parser.add_argument("--metric", help="regex whose first group is the numeric outcome")
    parser.add_argument(
        "--metric-missing",
        choices=["error", "fail"],
        default="error",
        help="no match for --metric: stop (default), or record the run as a fail",
    )
    parser.add_argument("--randomize", action="store_true", help="shuffle order per sweep")
    parser.add_argument("--seed", type=int, help="fix the shuffle for reproducibility")
    parser.add_argument(
        "--timeout",
        type=float,
        help="seconds per run; a timeout is a fail and ends the processes the command started; "
        "with this option the command has no terminal, so it cannot ask for a password",
    )
    parser.add_argument("--shell", action="store_true", help="run through the shell")
    parser.add_argument(
        "--only", type=int, action="append", help="run just these rows, where results are missing"
    )
    parser.add_argument(
        "--redo",
        action="store_true",
        help="erase the recorded results of the selected rows and run them again",
    )
    parser.add_argument("--dry-run", action="store_true", help="print the commands, run nothing")
    return parser.parse_args(argv, namespace=Arguments())


def main(argv: Sequence[str]) -> None:
    opts = parse_arguments(argv)
    if opts.repeats is not None and opts.repeats < 1:
        raise ValueError("--repeats is sweeps of the array: 1 or more")
    if opts.timeout is not None and not 0 < opts.timeout <= MAX_TIMEOUT_SECONDS:
        raise ValueError(f"--timeout is seconds per run: above 0, at most {MAX_TIMEOUT_SECONDS}")

    state = experiment.load(opts.slug, opts.store)
    good, bad = state["baselines"]["good"], state["baselines"]["bad"]
    if (good is None or bad is None) and not opts.dry_run:
        raise ValueError(
            "baselines are not recorded — the known-good config must pass and "
            "the known-bad one must fail before the array is worth running "
            f"(`experiment.py baseline {opts.slug} --good ... --bad ...`)"
        )

    repeats = opts.repeats or max(1, state.get("repeats", 1))
    order = pending(state, opts.only, opts.redo, repeats)
    if not order:
        rows = "the rows named by --only have their" if opts.only else "every row has its"
        print(f"nothing left to run — {rows} results")
        return
    commands = {
        run["run"]: substitute(opts.cmd, run["values"], opts.shell)
        for run in state["runs"]
        if run["run"] in order
    }
    if opts.metric:
        check_metric(opts.metric)
    if not opts.shell and not opts.dry_run:
        check_programs(commands.values())
    if opts.redo:
        for run in state["runs"]:
            if run["run"] in order:
                run["results"] = []
        if not opts.dry_run:
            experiment.save(state, opts.store)

    rnd = random.Random(opts.seed)
    # What a row still owes, not what the sheet asks for as a whole: a resumed
    # array holds results already, and running the full count for every
    # selected row again is what unbalances the repetition count the whole-array
    # sweep exists to keep even.
    done = {run["run"]: len(run["results"]) for run in state["runs"]}
    for sweep in range(1, repeats + 1):
        sequence = [index for index in order if done[index] < sweep]
        if not sequence:
            continue
        if opts.randomize:
            rnd.shuffle(sequence)
        for index in sequence:
            done[index] += 1
            command = commands[index]
            label = f"sweep {sweep}/{repeats} run {index}"
            if opts.dry_run:
                print(f"{label}: {command}")
                continue
            log_path = os.path.join(
                opts.store, f"{opts.slug}-logs", f"run-{index}-sweep-{sweep}.log"
            )
            result = measure(opts, command, label, log_path)
            state = experiment.record(experiment.load(opts.slug, opts.store), index, [result], [])
            experiment.save(state, opts.store)
            print(f"{label}: {result}")

    if not opts.dry_run:
        print()
        print(experiment.describe(experiment.load(opts.slug, opts.store)))


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (ValueError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(2) from None
