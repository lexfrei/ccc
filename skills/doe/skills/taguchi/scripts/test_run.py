"""Runnable with pytest or directly: python3 test_run.py"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import tempfile
from collections.abc import Callable
from functools import partial
from typing import Final
from unittest import mock

import experiment
import run as runner
from run_cli import run_cli

SKILL_DIRECTORY: Final = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def opened(store: str, repeats: int = 1, baselines: bool = True) -> experiment.State:
    state = experiment.create(
        "flaky lockfile",
        ["os=ubuntu,macos", "node=18,20", "cache=warm,cold"],
        "",
        repeats,
        None,
        store,
    )
    if baselines:
        state["baselines"] = {"good": "pass", "bad": "fail"}
        experiment.save(state, store)
    return state


def test_substitute_quotes_unless_shell() -> None:
    values = {"os": "ubuntu 24", "node": "18"}
    assert runner.substitute("t {os} {node}", values, False) == "t 'ubuntu 24' 18"
    assert runner.substitute("t {os}", values, True) == "t ubuntu 24"
    try:
        runner.substitute("t {missing}", values, False)
    except ValueError as error:
        assert "os, node" in str(error)
        return
    raise AssertionError("accepted a template naming an unknown factor")


def test_extract_reads_the_first_group() -> None:
    assert runner.extract(r"p95=([0-9.]+)", "noise\np95=12.5ms\n") == 12.5
    assert runner.extract(r"[0-9]+", "answer 42") == 42.0
    assert runner.extract(r"p99=([0-9.]+)", "p95=1") is None
    try:
        runner.extract(r"(p95)", "p95=1")
    except ValueError:
        return
    raise AssertionError("accepted a non-numeric capture")


def test_execute_records_code_and_log() -> None:
    with tempfile.TemporaryDirectory() as store:
        log = os.path.join(store, "logs", "one.log")
        code, output = runner.execute("echo hello", False, None, log)
        assert code == 0 and "hello" in output
        with open(log) as handle:
            assert "hello" in handle.read()
        code, _ = runner.execute("false", False, None, None)
        assert code != 0


def test_timeout_is_reported_not_raised() -> None:
    code, output = runner.execute("tail -f /dev/null", False, 0.05, None)
    assert code is None
    assert "timed out" in output


def test_pending_respects_only_and_redo() -> None:
    with tempfile.TemporaryDirectory() as store:
        state = opened(store)
        experiment.record(state, 1, ["pass"], [])
        assert runner.pending(state, None, False) == [2, 3, 4]
        assert runner.pending(state, None, True) == [1, 2, 3, 4]
        assert runner.pending(state, [2], False) == [2]
        try:
            runner.pending(state, [9], False)
        except ValueError:
            return
        raise AssertionError("accepted a row outside the array")


def test_run_without_baselines_is_refused() -> None:
    with tempfile.TemporaryDirectory() as store:
        opened(store, baselines=False)
        try:
            runner.main(["flaky-lockfile", "--cmd", "true", "--store", store])
        except ValueError as error:
            assert "baselines" in str(error)
            return
        raise AssertionError("ran an array with no baselines")


def test_end_to_end_fills_the_journal() -> None:
    with tempfile.TemporaryDirectory() as store:
        opened(store, repeats=2)
        runner.main(
            [
                "flaky-lockfile",
                "--cmd",
                "echo p95={node}",
                "--metric",
                r"p95=([0-9.]+)",
                "--store",
                store,
                "--randomize",
                "--seed",
                "3",
            ]
        )
        state = experiment.load("flaky-lockfile", store)
        assert experiment.outstanding(state) == []
        for row in state["runs"]:
            assert row["results"] == [row["values"]["node"]] * 2
        assert os.path.isdir(os.path.join(store, "flaky-lockfile-logs"))


def test_binary_outcome_comes_from_the_exit_code() -> None:
    with tempfile.TemporaryDirectory() as store:
        opened(store)
        runner.main(
            [
                "flaky-lockfile",
                "--cmd",
                "test {node} = 18",
                "--store",
                store,
            ]
        )
        state = experiment.load("flaky-lockfile", store)
        for row in state["runs"]:
            expected = "pass" if row["values"]["node"] == "18" else "fail"
            assert row["results"] == [expected]


def test_metric_missing_can_be_recorded_as_a_fail() -> None:
    with tempfile.TemporaryDirectory() as store:
        opened(store)
        runner.main(
            [
                "flaky-lockfile",
                "--cmd",
                "echo lap={node}",
                "--metric",
                r"p95=([0-9.]+)",
                "--metric-missing",
                "fail",
                "--store",
                store,
            ]
        )
        state = experiment.load("flaky-lockfile", store)
        assert all(row["results"] == ["fail"] for row in state["runs"])


def test_metric_missing_defaults_to_stopping() -> None:
    with tempfile.TemporaryDirectory() as store:
        opened(store)
        try:
            runner.main(
                ["flaky-lockfile", "--cmd", "true", "--metric", r"p95=([0-9.]+)", "--store", store]
            )
        except ValueError as error:
            assert "--metric-missing fail" in str(error)
            return
        raise AssertionError("silently accepted a run with no measurement")


def test_resume_tops_up_every_row_to_the_repeat_count() -> None:
    """The reason repeats sweep the whole array is a balanced repetition count;
    a resumed sheet used to re-run the full count on top of what it already
    held, which unbalances exactly that."""
    with tempfile.TemporaryDirectory() as store:
        state = opened(store, repeats=3)
        experiment.record(state, 1, ["pass"], [])
        experiment.record(state, 2, ["pass"], [])
        experiment.save(state, store)
        runner.main(["flaky-lockfile", "--cmd", "true", "--store", store])
        state = experiment.load("flaky-lockfile", store)
        assert [len(row["results"]) for row in state["runs"]] == [3, 3, 3, 3]
        assert experiment.outstanding(state) == []


def test_repeats_flag_tops_a_finished_sheet_up() -> None:
    with tempfile.TemporaryDirectory() as store:
        opened(store, repeats=1)
        runner.main(["flaky-lockfile", "--cmd", "true", "--store", store])
        runner.main(["flaky-lockfile", "--cmd", "true", "--store", store, "--repeats", "2"])
        state = experiment.load("flaky-lockfile", store)
        assert [len(row["results"]) for row in state["runs"]] == [2, 2, 2, 2]


def test_redo_replaces_rather_than_adds() -> None:
    with tempfile.TemporaryDirectory() as store:
        opened(store, repeats=2)
        runner.main(["flaky-lockfile", "--cmd", "true", "--store", store])
        runner.main(["flaky-lockfile", "--cmd", "true", "--store", store, "--redo"])
        state = experiment.load("flaky-lockfile", store)
        assert [len(row["results"]) for row in state["runs"]] == [2, 2, 2, 2]


def test_timeout_keeps_what_both_streams_said() -> None:
    expired = subprocess.TimeoutExpired("bench", 1.5, output=b"out \xff", stderr=b" err")
    with mock.patch.object(runner, "run_limited", side_effect=expired):
        code, output = runner.execute("bench", False, 1.5, None)
    assert code is None
    assert output == "out \ufffd\n err\n[timed out after 1.5s]"


def test_cli_runs_what_is_open_and_then_nothing() -> None:
    with tempfile.TemporaryDirectory() as store:
        experiment.save(experiment.record(opened(store), 1, ["pass"], []), store)
        argv = ("flaky-lockfile", "--cmd", "true", "--store", store)
        code, out, err = run_cli("run.py", *argv)
        assert (code, err) == (0, "")
        assert "sweep 1/1 run 2: pass" in out
        assert "Every row is in." in out
        code, out, err = run_cli("run.py", *argv)
        assert (code, err) == (0, "")
        assert out == "nothing left to run — every row has its results\n"


def test_dry_run_prints_the_commands() -> None:
    with tempfile.TemporaryDirectory() as store:
        opened(store, baselines=False)
        code, out, err = run_cli(
            "run.py", "flaky-lockfile", "--cmd", "bench {os} {node}", "--store", store, "--dry-run"
        )
        assert (code, err) == (0, "")
        assert out == (
            "sweep 1/1 run 1: bench ubuntu 18\n"
            "sweep 1/1 run 2: bench ubuntu 20\n"
            "sweep 1/1 run 3: bench macos 18\n"
            "sweep 1/1 run 4: bench macos 20\n"
        )
        assert experiment.outstanding(experiment.load("flaky-lockfile", store)) == [1, 2, 3, 4]


def test_only_with_redo_reruns_the_named_row() -> None:
    with tempfile.TemporaryDirectory() as store:
        state = opened(store)
        for index in (1, 2, 3, 4):
            experiment.record(state, index, ["pass"], [])
        experiment.save(state, store)
        runner.main(["flaky-lockfile", "--cmd", "false", "--store", store, "--only", "3", "--redo"])
        state = experiment.load("flaky-lockfile", store)
        assert [row["results"] for row in state["runs"]] == [["pass"], ["pass"], ["fail"], ["pass"]]


def test_cli_reports_a_missing_experiment() -> None:
    with tempfile.TemporaryDirectory() as store:
        code, out, err = run_cli("run.py", "nope", "--cmd", "true", "--store", store)
        assert (code, out) == (2, "")
        assert err.startswith("error: no experiment 'nope'")


def finished(store: str, repeats: int = 1) -> experiment.State:
    """An experiment whose every row holds `repeats` passes."""
    state = opened(store, repeats=repeats)
    for row in state["runs"]:
        row["results"] = ["pass"] * repeats
    experiment.save(state, store)
    return state


def results(store: str) -> list[list[str]]:
    return [row["results"] for row in experiment.load("flaky-lockfile", store)["runs"]]


def test_dry_run_leaves_the_recorded_results_alone() -> None:
    for selection in (["--redo"], ["--only", "2", "--redo"]):
        with tempfile.TemporaryDirectory() as store:
            finished(store)
            code, out, _ = run_cli(
                "run.py",
                *("flaky-lockfile", "--cmd", "echo {os}", "--store", store, "--dry-run"),
                *selection,
            )
            assert code == 0
            assert "run 2: echo ubuntu" in out
            assert results(store) == [["pass"]] * 4


def test_timeout_with_output_on_one_stream_is_reported() -> None:
    streams: list[tuple[bytes | None, bytes | None]] = [(b"said", None), (None, b"said")]
    for stdout, stderr in streams:
        expired = subprocess.TimeoutExpired("bench", 1.5, output=stdout, stderr=stderr)
        with mock.patch.object(runner, "run_limited", side_effect=expired):
            assert runner.execute("bench", False, 1.5, None) == (
                None,
                "said\n[timed out after 1.5s]",
            )


def test_a_timed_out_run_is_a_fail_even_when_the_metric_matches() -> None:
    expired = subprocess.TimeoutExpired("bench", 1.5, output=b"p95=7", stderr=None)
    for metric in (r"p95=([0-9]+)", r"after ([0-9.]+)s", r"p99=([0-9]+)"):
        with tempfile.TemporaryDirectory() as store:
            opened(store)
            with mock.patch.object(subprocess, "run", side_effect=expired):
                runner.main(
                    ["flaky-lockfile", "--cmd", "true", "--metric", metric, "--store", store]
                )
            assert results(store) == [["fail"]] * 4, metric


def test_undecodable_output_is_logged_in_any_locale() -> None:
    """The mark for a broken byte does not exist in every encoding a log can be written in."""
    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, "run.log")
        code = f"import run; print(run.execute('sh bytes.sh', False, None, {path!r})[0])"
        with open(os.path.join(directory, "bytes.sh"), "w") as script:
            script.write("printf 'p95=5 \\377'\n")
        ascii_only = {"LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"}
        done = subprocess.run(
            [sys.executable, "-B", "-c", code],
            cwd=directory,
            env={**os.environ, **ascii_only, "PYTHONPATH": os.path.dirname(runner.__file__)},
            capture_output=True,
            text=True,
        )
        assert (done.returncode, done.stdout) == (0, "0\n"), done.stderr
        with open(path) as log:
            assert "p95=5 ?" in log.read()


def test_output_that_is_not_text_does_not_stop_the_sweep() -> None:
    code, output = runner.execute(r"printf 'p95=5 \377\n'", False, None, None)
    assert code == 0
    assert output == "p95=5 \ufffd\n"


def test_streams_do_not_fuse_into_one_number() -> None:
    _, output = runner.execute("printf 'p95=12'; printf '34\\n' >&2", True, None, None)
    assert output == "p95=12\n34\n"
    assert runner.extract(r"p95=([0-9]+)", output) == 12.0


def test_a_command_that_cannot_run_is_refused_before_results_are_cleared() -> None:
    bad = {
        "echo {}": "--cmd references '0' but the factors are: os, node, cache",
        "echo {os.upper}": "--cmd references 'os.upper'",
        "echo {os[0]}": "--cmd references 'os[0]'",
        "echo {os": "expected '}' before end of string",
        "echo 'x": "No closing quotation",
        " ": "--cmd is empty",
        "no-such-program {os}": "No such file or directory: 'no-such-program'",
        f"{SKILL_DIRECTORY}/SKILL.md {{os}}": "Permission denied",
    }
    for command, message in bad.items():
        with tempfile.TemporaryDirectory() as store:
            finished(store)
            code, out, err = run_cli(
                "run.py", "flaky-lockfile", "--cmd", command, "--store", store, "--redo"
            )
            assert (code, out) == (2, ""), command
            assert message in err, command
            assert results(store) == [["pass"]] * 4, command


def test_an_invalid_metric_regex_is_refused_before_results_are_cleared() -> None:
    with tempfile.TemporaryDirectory() as store:
        finished(store)
        code, out, err = run_cli(
            "run.py",
            *("flaky-lockfile", "--cmd", "true", "--metric", "(", "--store", store, "--redo"),
        )
        assert (code, out) == (2, "")
        assert err.startswith("error: --metric is not a valid regex: ")
        assert results(store) == [["pass"]] * 4


def test_an_empty_shell_command_is_refused() -> None:
    try:
        runner.substitute(" ", {}, True)
    except ValueError as error:
        assert "--cmd is empty" in str(error)
        return
    raise AssertionError("accepted a command that does nothing")


def test_a_factor_name_with_a_dot_can_be_substituted() -> None:
    assert runner.substitute("t {x.y}", {"x.y": "1"}, False) == "t 1"


def test_a_capture_that_measures_nothing_is_refused() -> None:
    for pattern, text, message in (
        (r"p95=(\d+)?", "p95=", "captured nothing"),
        (r"p95=(\S+)", "p95=nan", "not a finite number"),
        (r"p95=(\S+)", "p95=inf", "not a finite number"),
    ):
        try:
            runner.extract(pattern, text)
        except ValueError as error:
            assert message in str(error), text
            continue
        raise AssertionError(f"read a measurement out of {text}")


def test_repeats_that_differ_in_the_seventh_digit_stay_apart() -> None:
    # 1234569 - 1234567 = 2; with six digits both were 1.23457e+06 and differed by 0.
    recorded = []
    for printed in ("1234567", "1234569"):
        with tempfile.TemporaryDirectory() as store:
            opened(store)
            argv = ["flaky-lockfile", "--cmd", f"echo rss={printed}", "--metric", r"rss=(\S+)"]
            runner.main([*argv, "--store", store, "--only", "1"])
            recorded.append(float(results(store)[0][0]))
    assert recorded[1] - recorded[0] == 2


def test_a_measurement_is_recorded_without_rounding() -> None:
    # %g keeps six digits: 134217728 bytes became 1.34218e+08.
    for printed, recorded in (
        ("134217728", "134217728"),
        ("1234.5678", "1234.5678"),
        ("18.50", "18.5"),
        ("18", "18"),
    ):
        with tempfile.TemporaryDirectory() as store:
            opened(store)
            argv = ["flaky-lockfile", "--cmd", f"echo rss={printed}", "--metric", r"rss=(\S+)"]
            runner.main([*argv, "--store", store])
            assert results(store) == [[recorded]] * 4


def test_a_row_named_twice_runs_once_per_sweep() -> None:
    with tempfile.TemporaryDirectory() as store:
        opened(store)
        argv = ["flaky-lockfile", "--cmd", "true", "--store", store]
        runner.main([*argv, "--only", "2", "--only", "1", "--only", "2"])
        assert results(store) == [["pass"], ["pass"], [], []]


def test_counts_and_limits_out_of_range_are_refused() -> None:
    bad = [("--repeats", "0"), ("--repeats", "-1")]
    bad += [("--timeout", value) for value in ("0", "-1", "nan", "inf", "3e6")]
    for option, value in bad:
        with tempfile.TemporaryDirectory() as store:
            opened(store)
            argv = ("flaky-lockfile", "--cmd", "true", "--store", store)
            code, out, err = run_cli("run.py", *argv, f"{option}={value}")
            assert (code, out) == (2, ""), (option, value)
            assert err.startswith(f"error: {option} is "), (option, value)
            assert results(store) == [[]] * 4


def test_only_fills_in_what_is_missing() -> None:
    with tempfile.TemporaryDirectory() as store:
        state = opened(store, repeats=2)
        experiment.record(state, 1, ["pass", "pass"], [])
        experiment.record(state, 2, ["pass"], [])
        experiment.save(state, store)
        argv = ("flaky-lockfile", "--cmd", "false", "--store", store, "--only", "1")
        code, out, _ = run_cli("run.py", *argv)
        assert code == 0
        assert out == "nothing left to run — the rows named by --only have their results\n"
        assert run_cli("run.py", *argv, "--only", "2").code == 0
        assert results(store) == [["pass", "pass"], ["pass", "fail"], [], []]


def is_running(pid: int) -> bool:
    """Whether the process still executes; one that was killed may linger as a zombie."""
    listed = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False
    )
    return listed.stdout.strip() != "" and not listed.stdout.strip().startswith("Z")


def child_outlives(stop: Callable[[], object]) -> bool:
    """Call `stop` in the wait for a shell that has started a child of its own."""
    children: list[int] = []

    def interrupted(process: subprocess.Popen[str], *_: object, **__: object) -> None:
        assert process.stdout is not None
        children.append(int(process.stdout.readline()))
        stop()

    patched = mock.patch.object(subprocess.Popen, "communicate", interrupted)
    with patched, contextlib.suppress(KeyboardInterrupt, SystemExit):
        runner.execute("tail -f /dev/null & echo $!; wait", True, 30.0, None)
    try:
        return is_running(children[0])
    finally:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(children[0], signal.SIGKILL)


def test_a_timeout_ends_what_the_command_started() -> None:
    timeout = mock.Mock(side_effect=subprocess.TimeoutExpired("sh", 30.0))
    assert not child_outlives(timeout)


def test_ctrl_c_ends_what_the_command_started() -> None:
    assert not child_outlives(lambda: signal.raise_signal(signal.SIGINT))


def test_a_fatal_signal_ends_what_the_command_started() -> None:
    for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT):
        before = signal.getsignal(number)
        assert not child_outlives(partial(signal.raise_signal, number))
        assert signal.getsignal(number) == before


def test_a_fatal_signal_leaves_with_its_own_exit_code() -> None:
    with mock.patch.object(
        subprocess.Popen, "communicate", lambda *_, **__: signal.raise_signal(signal.SIGTERM)
    ):
        try:
            runner.run_limited("exec tail -f /dev/null", True, 30.0)
        except SystemExit as error:
            assert error.code == 128 + signal.SIGTERM
            return
    raise AssertionError("the signal was swallowed")


def test_an_ignored_hangup_stays_ignored() -> None:
    before = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        hangup = "kill -HUP $PPID; echo survived"
        assert runner.execute(hangup, True, 30.0, None) == (0, "survived\n")
    finally:
        signal.signal(signal.SIGHUP, before)


def test_a_command_within_the_limit_reports_as_usual() -> None:
    assert runner.execute("printf 'p95=5'", False, 30.0, None) == (0, "p95=5")
    assert runner.execute("exit 3", True, 30.0, None) == (3, "")


def test_a_metric_that_cannot_be_read_names_the_run_and_its_log() -> None:
    with tempfile.TemporaryDirectory() as store:
        opened(store)
        argv = ("flaky-lockfile", "--store", store, "--cmd", "echo p95=nan", "--only", "2")
        code, _, err = run_cli("run.py", *argv, "--metric", r"p95=(\S+)")
        assert code == 2
        assert "sweep 1/1 run 2: --metric captured 'nan', which is not a finite number" in err
        assert "run-2-sweep-1.log" in err


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"{name}: ok")
