"""Runnable with pytest or directly: python3 test_watch.py"""

import io
import json
import subprocess
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, replace
from unittest.mock import patch

import watch
from watch import Finding, ListingError, Session

WORKER: Session = Session("a", name="worker", pid=100, kind="interactive", cwd="/repo")
BUSY: Session = replace(WORKER, status="busy")
QUESTION: Session = replace(WORKER, status="waiting", waiting_for="input needed")
PERMISSION: Session = replace(WORKER, status="waiting", waiting_for="permission prompt")
OTHER: Session = replace(BUSY, session_id="b", pid=200)
CALLER: Session = replace(QUESTION, session_id="me", pid=300)


class FakeWorld:
    """Serves one sample per poll, repeating the last; only sleeping moves the clock."""

    def __init__(self, *samples: list[Session] | ListingError) -> None:
        self.samples = samples
        self.now = 0.0
        self.polls = 0

    def sample(self) -> list[Session]:
        current = self.samples[min(self.polls, len(self.samples) - 1)]
        self.polls += 1
        if isinstance(current, ListingError):
            raise current
        return current

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def watch(
        self,
        *listed: Session,
        interval: float = 15,
        threshold: float = 30,
        timeout: float = 120,
    ) -> list[Finding]:
        return watch.watch(
            self.sample,
            frozenset({"a", "b"}),
            {session.session_id or "": session for session in listed},
            interval=interval,
            threshold=threshold,
            timeout=timeout,
            clock=self.clock,
            sleep=self.sleep,
        )


class WatchTests(unittest.TestCase):
    def test_a_wait_is_reported_only_once_it_reaches_the_threshold(self) -> None:
        world = FakeWorld([PERMISSION])
        self.assertEqual(world.watch(BUSY), [Finding("stuck", PERMISSION, 30)])
        self.assertEqual(world.polls, 3)

    def test_sessions_that_are_not_waiting_never_fire(self) -> None:
        idle = replace(OTHER, status="idle")
        world = FakeWorld([BUSY, idle])
        self.assertEqual(world.watch(BUSY, idle), [])
        self.assertEqual(world.now, 120)

    def test_an_untracked_session_never_fires(self) -> None:
        stranger = replace(QUESTION, session_id="stranger")
        nameless = replace(QUESTION, session_id=None)
        self.assertEqual(FakeWorld([BUSY, stranger, nameless]).watch(BUSY), [])

    def test_an_answered_prompt_restarts_the_timer(self) -> None:
        world = FakeWorld([QUESTION], [QUESTION], [BUSY], [QUESTION])
        self.assertEqual(world.watch(BUSY), [Finding("stuck", QUESTION, 30)])
        self.assertEqual(world.now, 45 + 30)

    def test_a_different_prompt_restarts_the_timer(self) -> None:
        world = FakeWorld([QUESTION], [QUESTION], [PERMISSION])
        self.assertEqual(world.watch(BUSY), [Finding("stuck", PERMISSION, 30)])
        self.assertEqual(world.now, 30 + 30)

    def test_a_blocked_background_session_fires(self) -> None:
        blocked = Session("a", short_id="a1", kind="background", state="blocked")
        self.assertEqual(FakeWorld([blocked]).watch(), [Finding("stuck", blocked, 30)])

    def test_only_sessions_past_the_threshold_are_reported(self) -> None:
        late = replace(OTHER, status="waiting")
        world = FakeWorld([QUESTION, OTHER], [QUESTION, late])
        self.assertEqual(world.watch(BUSY, OTHER), [Finding("stuck", QUESTION, 30)])

    def test_the_last_sample_lands_on_the_deadline(self) -> None:
        found = FakeWorld([QUESTION]).watch(interval=50, threshold=70, timeout=70)
        self.assertEqual(found, [Finding("stuck", QUESTION, 70)])

    def test_a_session_that_vanishes_is_gone_not_quiet(self) -> None:
        world = FakeWorld([BUSY, OTHER], [OTHER])
        self.assertEqual(world.watch(BUSY, OTHER), [Finding("gone", BUSY)])
        self.assertEqual(world.now, 15)

    def test_a_session_that_vanishes_before_the_first_poll_is_gone(self) -> None:
        self.assertEqual(FakeWorld([OTHER]).watch(BUSY), [Finding("gone", BUSY)])

    def test_a_session_listed_late_is_tracked_from_then_on(self) -> None:
        world = FakeWorld([OTHER], [BUSY, OTHER], [OTHER])
        self.assertEqual(world.watch(OTHER), [Finding("gone", BUSY)])

    def test_gone_and_stuck_are_reported_together(self) -> None:
        world = FakeWorld([QUESTION, OTHER], [QUESTION, OTHER], [QUESTION])
        self.assertEqual(world.watch(), [Finding("gone", OTHER), Finding("stuck", QUESTION, 30)])

    def test_a_passing_listing_failure_keeps_the_timer(self) -> None:
        world = FakeWorld([QUESTION], ListingError("boom"), [QUESTION])
        self.assertEqual(world.watch(BUSY), [Finding("stuck", QUESTION, 30)])

    def test_scattered_listing_failures_never_add_up(self) -> None:
        boom = ListingError("boom")
        world = FakeWorld([BUSY], boom, boom, [BUSY], boom, boom, [BUSY])
        self.assertEqual(world.watch(BUSY), [])

    def test_a_waiting_process_is_not_hidden_by_a_busy_one_with_the_same_id(self) -> None:
        for rows in ([QUESTION, BUSY], [BUSY, QUESTION]):
            with self.subTest(rows):
                self.assertEqual(FakeWorld(rows).watch(), [Finding("stuck", QUESTION, 30)])

    def test_a_listing_that_keeps_failing_is_an_error(self) -> None:
        with self.assertRaisesRegex(ListingError, "boom"):
            FakeWorld([BUSY], ListingError("boom")).watch(BUSY)


class FindingTests(unittest.TestCase):
    def test_a_stuck_session_carries_the_prompt_and_the_wait(self) -> None:
        self.assertEqual(
            json.loads(Finding("stuck", QUESTION, 30).to_json()),
            {
                "finding": "stuck",
                "sessionId": "a",
                "name": "worker",
                "pid": 100,
                "kind": "interactive",
                "cwd": "/repo",
                "waitingFor": "input needed",
                "waitedSeconds": 30,
            },
        )

    def test_a_gone_session_does_not_repeat_its_last_prompt(self) -> None:
        printed = json.loads(Finding("gone", QUESTION).to_json())
        self.assertEqual(printed["finding"], "gone")
        self.assertNotIn("waitingFor", printed)
        self.assertNotIn("waitedSeconds", printed)


class ListingTests(unittest.TestCase):
    def test_every_used_field_is_read(self) -> None:
        interactive = {
            "sessionId": "a",
            "name": "worker",
            "pid": 100,
            "kind": "interactive",
            "cwd": "/repo",
            "startedAt": 1,
            "status": "waiting",
            "waitingFor": "input needed",
        }
        background = {"id": "b1", "kind": "background", "state": "done", "name": None}
        self.assertEqual(
            watch.parse_listing(json.dumps([interactive, background])),
            [QUESTION, Session(short_id="b1", kind="background", state="done")],
        )

    def test_no_sessions_is_a_valid_listing(self) -> None:
        self.assertEqual(watch.parse_listing("[]"), [])

    def test_unusable_output_is_a_listing_error(self) -> None:
        for text in (
            "",
            "not json",
            '{"error": 1}',
            '["row"]',
            '[{"pid": "42", "status": "idle"}]',
            '[{"sessionId": 1, "status": "idle"}]',
            '[{"sessionId": "a", "activity": "waiting"}]',
        ):
            with self.subTest(text), self.assertRaises(ListingError):
                watch.parse_listing(text)

    def test_the_cli_output_is_parsed(self) -> None:
        done = subprocess.CompletedProcess([], 0, stdout='[{"status": "idle"}]')
        with patch("subprocess.run", return_value=done) as run:
            self.assertEqual(watch.list_sessions(), [Session(status="idle")])
        self.assertEqual(run.call_args.args, (["claude", "agents", "--json"],))

    def test_a_failing_cli_is_a_listing_error(self) -> None:
        for error in (
            FileNotFoundError("claude"),
            subprocess.TimeoutExpired("claude", 1),
            subprocess.CalledProcessError(1, "claude", stderr="bad"),
        ):
            with (
                self.subTest(error),
                patch("subprocess.run", side_effect=error),
                self.assertRaises(ListingError),
            ):
                watch.list_sessions()

    def test_the_caller_is_excluded_by_id_and_by_pid(self) -> None:
        nameless = Session(state="blocked")
        everyone = [BUSY, CALLER, nameless]
        for caller in ({"CLAUDE_CODE_SESSION_ID": "me"}, {"CLAUDE_PID": "300"}):
            with (
                self.subTest(caller),
                patch.dict("os.environ", caller, clear=True),
                patch.object(watch, "list_sessions", return_value=everyone),
            ):
                self.assertEqual(watch.list_other_sessions(), [BUSY, nameless])


@dataclass
class Outcome:
    code: str | int | None
    findings: list[dict[str, str | int]]
    stderr: str
    polls: int


def run_main(*args: str, world: FakeWorld | None = None) -> Outcome:
    world = world or FakeWorld([BUSY, OTHER, CALLER])
    out, err = io.StringIO(), io.StringIO()
    code: str | int | None
    with (
        patch("sys.argv", ["watch.py", *args]),
        patch.dict("os.environ", {"CLAUDE_CODE_SESSION_ID": "me"}),
        patch.object(watch, "list_sessions", world.sample),
        patch.object(watch.watch, "__kwdefaults__", vars_of(world)),
        redirect_stdout(out),
        redirect_stderr(err),
    ):
        try:
            code = watch.main()
        except SystemExit as stop:
            code = stop.code
    findings = [json.loads(line) for line in out.getvalue().splitlines()]
    return Outcome(code, findings, err.getvalue(), world.polls)


def vars_of(world: FakeWorld) -> dict[str, object]:
    return {"clock": world.clock, "sleep": world.sleep}


class CommandLineTests(unittest.TestCase):
    def test_watching_requires_an_explicit_list(self) -> None:
        outcome = run_main()
        self.assertEqual((outcome.code, outcome.polls), (2, 0))
        self.assertIn("--session-id is required", outcome.stderr)

    def test_ids_repeat_and_split_on_commas(self) -> None:
        parsed = watch.build_parser().parse_args(["--session-id", "a, b", "--session-id", "c"])
        self.assertEqual(parsed.session_id, ["a", "b", "c"])

    def test_stuck_session_exits_zero(self) -> None:
        outcome = run_main("--session-id", "a", world=FakeWorld([QUESTION]))
        self.assertEqual(outcome.code, 0)
        [found] = outcome.findings
        self.assertEqual((found["finding"], found["waitedSeconds"]), ("stuck", 180))

    def test_vanished_session_exits_zero(self) -> None:
        outcome = run_main("--session-id", "a", world=FakeWorld([BUSY], [OTHER]))
        self.assertEqual(outcome.code, 0)
        self.assertEqual([f["finding"] for f in outcome.findings], ["gone"])

    def test_timeout_has_its_own_exit_code(self) -> None:
        outcome = run_main("--session-id", "a")
        self.assertEqual((outcome.code, outcome.findings), (watch.EXIT_TIMEOUT, []))
        self.assertIn("within 3600 s", outcome.stderr)

    def test_an_unknown_id_is_named_and_the_rest_are_watched(self) -> None:
        outcome = run_main("--session-id", "a,missing", world=FakeWorld([QUESTION]))
        self.assertIn("missing", outcome.stderr)
        self.assertEqual([f["sessionId"] for f in outcome.findings], ["a"])

    def test_a_list_with_nobody_to_watch_is_rejected(self) -> None:
        for ids in ("missing", "me"):
            with self.subTest(ids):
                outcome = run_main("--session-id", ids)
                self.assertEqual((outcome.code, outcome.polls), (2, 1))
                self.assertIn(ids, outcome.stderr)

    def test_once_reads_everyone_but_the_caller_without_a_duration(self) -> None:
        waiting = replace(OTHER, status="waiting")
        world = FakeWorld([QUESTION, BUSY, waiting, CALLER])
        outcome = run_main("--once", world=world)
        self.assertEqual((outcome.code, outcome.polls), (0, 1))
        self.assertEqual([f["sessionId"] for f in outcome.findings], ["a", "b"])
        self.assertNotIn("waitedSeconds", outcome.findings[0])

    def test_once_with_a_list_filters_to_it(self) -> None:
        world = FakeWorld([QUESTION, replace(OTHER, status="waiting")])
        outcome = run_main("--once", "--session-id", "b", world=world)
        self.assertEqual([f["sessionId"] for f in outcome.findings], ["b"])

    def test_once_with_nobody_waiting_is_a_success(self) -> None:
        outcome = run_main("--once")
        self.assertEqual((outcome.code, outcome.findings), (0, []))

    def test_a_broken_listing_is_an_error_not_silence(self) -> None:
        outcome = run_main("--once", world=FakeWorld(ListingError("boom")))
        self.assertIn("boom", str(outcome.code))

    def test_bad_values_are_rejected(self) -> None:
        for args in (
            ["--interval", "0"],
            ["--threshold", "-1"],
            ["--timeout", "nan"],
            ["--timeout", "soon"],
            ["--timeout", "10", "--threshold", "20"],
            ["--session-id", "a,"],
        ):
            with self.subTest(args):
                outcome = run_main("--session-id", "a", *args)
                self.assertEqual((outcome.code, outcome.polls), (2, 0))


if __name__ == "__main__":
    unittest.main()
