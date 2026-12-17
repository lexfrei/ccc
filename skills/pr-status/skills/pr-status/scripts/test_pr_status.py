import datetime
import io
import json
import os
import re
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))

import pr_status  # noqa: E402

NOW = datetime.datetime(2026, 12, 15, 12, 0, tzinfo=datetime.timezone.utc)
HEAD = "a" * 40


def user(login):
    return {"login": login, "__typename": "User"}


def bot(login):
    return {"login": login, "__typename": "Bot"}


def node(**over):
    base = {
        "number": 7,
        "title": "fix(x): y",
        "url": "https://github.com/o/r/pull/7",
        "isDraft": False,
        "state": "OPEN",
        "createdAt": "2026-12-01T10:00:00Z",
        "baseRefName": "main",
        "headRefOid": HEAD,
        "mergeable": "MERGEABLE",
        "mergeStateStatus": "BLOCKED",
        "reviewDecision": "REVIEW_REQUIRED",
        "author": user("me"),
        "repository": {"defaultBranchRef": {"name": "main"}},
        "reviewRequests": {"nodes": []},
        "reviewThreads": {"nodes": []},
        "reviews": {"nodes": []},
        "comments": {"nodes": []},
        "commits": {"nodes": [{"commit": {"statusCheckRollup": None}}]},
    }
    base.update(over)
    return base


def thread(author, at, resolved=False):
    return {"isResolved": resolved, "comments": {"nodes": [{"author": author, "createdAt": at}]}}


def review(author, state, at, body="", commit=HEAD):
    return {"author": author, "state": state, "submittedAt": at, "body": body, "commit": {"oid": commit}}


def comment(author, at, body="x"):
    return {"author": author, "createdAt": at, "body": body}


def checks(*contexts):
    return {"nodes": [{"commit": {"statusCheckRollup": {"contexts": {"nodes": list(contexts)}}}}]}


def run(name, conclusion, status="COMPLETED", started="2026-12-10T00:00:00Z", event="pull_request", workflow="ci"):
    return {"__typename": "CheckRun", "name": name, "conclusion": conclusion, "status": status,
            "startedAt": started, "checkSuite": {"workflowRun": {"event": event, "workflow": {"name": workflow}}}}


def status(context, state, created="2026-12-10T00:00:00Z"):
    return {"__typename": "StatusContext", "context": context, "state": state, "createdAt": created}


class Threads(unittest.TestCase):
    def test_counts_only_unresolved_threads_where_someone_else_spoke_last(self):
        s = pr_status.summarize(node(reviewThreads={"nodes": [
            thread(bot("rabbit"), "2026-12-10T00:00:00Z"),
            thread(user("me"), "2026-12-11T00:00:00Z"),
            thread(user("rev"), "2026-12-09T00:00:00Z", resolved=True),
        ]}), NOW)
        self.assertEqual(s["open_threads"], 1)


class ReviewBodies(unittest.TestCase):
    def test_bot_review_with_findings_after_my_last_word_is_unanswered(self):
        s = pr_status.summarize(node(
            comments={"nodes": [comment(user("me"), "2026-12-09T00:00:00Z")]},
            reviews={"nodes": [review(bot("rabbit"), "COMMENTED", "2026-12-10T00:00:00Z",
                                      body="## Actionable comments\n1")]}), NOW)
        self.assertEqual(s["bot_findings"], 1)

    def test_bot_review_items_that_link_their_own_thread_are_not_counted_twice(self):
        body = ("## Actionable comments\n<ol>\n"
                "<li><a href=\"https://github.com/o/r/pull/7#discussion_r1\">Fix A</a></li>\n"
                "<li><a href=\"https://github.com/o/r/pull/7#discussion_r2\">Fix B</a></li>\n</ol>")
        s = pr_status.summarize(node(reviews={"nodes": [
            review(bot("rabbit"), "COMMENTED", "2026-12-10T00:00:00Z", body=body)]}), NOW)
        self.assertEqual(s["bot_findings"], 0)

    def test_bot_review_items_without_a_thread_are_counted(self):
        body = ("## Actionable comments\n<ol>\n"
                "<li><div><strong>Use documentation prefixes.</strong></div><div>fixtures.yaml</div></li>\n"
                "<li><a href=\"https://github.com/o/r/pull/7#discussion_r2\">Fix B</a></li>\n</ol>")
        s = pr_status.summarize(node(reviews={"nodes": [
            review(bot("rabbit"), "COMMENTED", "2026-12-10T00:00:00Z", body=body)]}), NOW)
        self.assertEqual(s["bot_findings"], 1)

    def test_current_layout_counts_one_marker_per_finding_without_a_thread(self):
        body = ("<!-- actionable-findings-layout:v1 -->\n## Review comments\n#### Inline Comments\n<ol>\n"
                "<li>Fix A.<!-- actionable-inline:a1 --></li>\n<li>Fix B.<!-- actionable-inline:b2 --></li>\n</ol>\n"
                "<summary>Additional comments (2)</summary>\n<ul>\n"
                "<li><strong>Guard the cache.</strong><ul><li>first</li><li>second</li></ul>"
                "<!-- cr-comment:v1:03ad --></li>\n</ul>\n"
                "> **Pin the image.** registry.yaml<!-- cr-comment:v1:5bbc -->\n")
        self.assertEqual(pr_status.body_findings(body), 2)

    def test_current_layout_without_markers_has_nothing_outside_threads(self):
        body = ("<!-- actionable-findings-layout:v1 -->\n#### Inline Comments\n<ol>\n"
                "<li>Fix A.<ul><li>detail</li></ul><!-- actionable-inline:a1 --></li>\n</ol>\n"
                '<img alt="Nitpick" src="badge.svg">')
        self.assertEqual(pr_status.body_findings(body), 0)

    def test_architecture_rows_are_findings_without_a_thread(self):
        body = ("<!-- actionable-findings-layout:v1 -->\n#### Architecture Findings\n"
                "<!-- actionable-architecture-row:start -->\n<!-- severity:minor -->\n<div>Rollout loses Python-version alignment.</div>\n<!-- actionable-architecture-row:end -->\n<!-- actionable-architecture-row:start -->\n<!-- severity:minor -->\n<div>Rollout loses Python-version alignment.</div>\n<!-- actionable-architecture-row:end -->\n")
        self.assertEqual(pr_status.body_findings(body), 2)

    def test_an_architecture_row_also_flagged_inline_already_has_a_thread(self):
        row = ('<!-- actionable-architecture-row:start -->\n<div>{}</div>\n'
               '<!-- actionable-architecture-row:end -->\n\n{}</dd>\n')
        body = ("<!-- actionable-findings-layout:v1 -->\n#### Architecture Findings\n<dl>"
                + row.format("Shared writer leaks access.", "<em>Also flagged inline.</em>\n\n")
                + row.format("Windows ACL missing.", "<em>Also flagged inline.</em>\n\n")
                + row.format("Rollout loses version alignment.", "")
                + row.format("Retry storm on restart.", "") + "</dl>")
        self.assertEqual(pr_status.body_findings(body), 2)
        later = "<summary>Duplicate comments</summary><div>Also flagged inline in an earlier review.</div>"
        self.assertEqual(pr_status.body_findings(body + later), 2)

    def test_the_inline_flag_without_a_definition_list_is_read_right_after_the_row(self):
        row = ('<!-- actionable-architecture-row:start -->\n\n<sub>Major</sub> {}\n\n'
               '<!-- actionable-architecture-row:end -->\n\n{}')
        body = ("<!-- actionable-findings-layout:v1 -->\n#### Architecture Findings\n"
                + row.format("Queue head is dropped on failure.", "_Also flagged inline._\n\n")
                + row.format("Retries ignore the backoff.", "---\n\n")
                + "<details><summary>Prompt for all review comments with AI agents</summary>\n"
                  "Architecture: retries ignore the backoff. Also flagged inline: queue head.\n</dd></details>")
        self.assertEqual(pr_status.body_findings(body), 1)

    def test_every_counted_container_adds_up(self):
        body = ("<!-- actionable-findings-layout:v1 -->\n#### Inline Comments\n<ol>\n"
                "<li>Fix A.<!-- actionable-inline:a1 --></li>\n</ol>\n#### Architecture Findings\n"
                "<!-- actionable-architecture-row:start -->\n<!-- severity:minor -->\n<div>Rollout loses Python-version alignment.</div>\n<!-- actionable-architecture-row:end -->\n<!-- actionable-architecture-row:start -->\n<!-- severity:minor -->\n<div>Rollout loses Python-version alignment.</div>\n<!-- actionable-architecture-row:end -->\n"
                "<summary>Nitpick comments (3)</summary>\n"
                "<li>One.<!-- cr-comment:v1:01 --></li><li>Two.<!-- cr-comment:v1:02 --></li>"
                "<li>Three.<!-- cr-comment:v1:03 --></li>")
        self.assertEqual(pr_status.body_findings(body), 5)

    def test_follow_up_comments_are_counted_by_marker_without_list_items(self):
        body = ("## Follow-up Comments\n<details><summary>Suggested test assertion</summary>"
                "use assertEqual<!-- cr-comment:v1:75bd --></details>")
        self.assertEqual(pr_status.body_findings(body), 1)

    def test_inline_comment_items_have_their_own_thread_and_are_not_counted(self):
        body = ("## Review comments\n#### Inline Comments\n<ol>\n"
                "<li>Document the re-export.<!-- actionable-inline:c03c --></li>\n"
                "<li>Add the golden.<!-- actionable-inline:2d6c --></li>\n</ol>\n"
                "<summary>Nitpick comments (1)</summary><ol>\n"
                "<li><div><strong>Extend coverage.</strong></div><div>app.zig</div></li>\n</ol>")
        s = pr_status.summarize(node(reviews={"nodes": [
            review(bot("rabbit"), "COMMENTED", "2026-12-10T00:00:00Z", body=body)]}), NOW)
        self.assertEqual(s["bot_findings"], 1)

    def test_a_classic_header_counting_inline_comments_is_not_a_body_finding(self):
        body = ("<!-- coderabbit-ai-generated:v1 -->\n\n**Actionable comments posted: 1**\n\n---\n\n"
                "<details><summary>Prompt to fix all issues</summary><dl><dd>Inline comments: line 184</dd></dl></details>")
        self.assertEqual(pr_status.body_findings(body), 0)

    def test_a_classic_section_without_list_items_is_counted_by_its_header(self):
        body = ("**Actionable comments posted: 2**\n\n<details>\n<summary>Nitpick comments (3)</summary><blockquote>"
                "`12-15`: **Name it.**</blockquote></details>\n"
                "<details>\n<summary>Outside diff range comments (1)</summary><blockquote>`3`: **Pin.**</blockquote></details>")
        self.assertEqual(pr_status.body_findings(body), 4)

    def test_additional_comments_before_the_v1_layout_are_confirmations_not_findings(self):
        body = ("<details>\n<summary>🔇 Additional comments (2)</summary><blockquote>\n"
                "<details>\n<summary>src/embed.rs (2)</summary><blockquote>\n"
                "`10-12`: **LGTM!**<!-- cr-comment:v1:aa01 -->\n`20-24`: **LGTM!**<!-- cr-comment:v1:aa02 -->\n"
                "</blockquote></details>\n</blockquote></details>\n"
                "<details>\n<summary>🧹 Nitpick comments (1)</summary><blockquote>\n"
                "`3`: **Name the constant.**<!-- cr-comment:v1:bb01 -->\n</blockquote></details>")
        self.assertEqual(pr_status.body_findings(body), 1)

    def test_additional_comments_in_the_v1_layout_are_findings(self):
        body = ("<!-- actionable-findings-layout:v1 -->\n<details>\n<summary>Additional comments (2)</summary><blockquote>\n"
                "`10`: **Guard it.**<!-- cr-comment:v1:aa01 -->\n`20`: **Pin it.**<!-- cr-comment:v1:aa02 -->\n"
                "</blockquote></details>")
        self.assertEqual(pr_status.body_findings(body), 2)

    def test_only_the_classic_heading_is_skipped(self):
        item = ("<blockquote>\n`1-3`: **Preserve nonempty whitespace-only pages.**<!-- cr-comment:v1:cc01 -->\n"
                "</blockquote></details>")
        icon = '<picture><img src="info.svg" alt=""></picture>'
        for summary in (f"{icon} Additional comments: 1", f"{icon} Additional comments (1)", "Additional comments: 1"):
            body = f"<details>\n<summary>{summary}</summary>{item}"
            self.assertEqual(pr_status.body_findings(body), 1, summary)

    def test_a_matching_heading_inside_a_dropped_section_does_not_reopen_it(self):
        body = ("<details>\n<summary>🔇 Additional comments (3)</summary><blockquote>\n"
                "<details>\n<summary>♻️ Duplicate comments (1)</summary><blockquote>\n"
                "`1`: **LGTM!**<!-- cr-comment:v1:aa01 -->\n</blockquote></details>\n"
                "`5`: **LGTM!**<!-- cr-comment:v1:aa02 -->\n`9`: **LGTM!**<!-- cr-comment:v1:aa03 -->\n"
                "</blockquote></details>\n"
                "<details>\n<summary>🧹 Nitpick comments (1)</summary><blockquote>\n"
                "`3`: **Name it.**<!-- cr-comment:v1:bb01 -->\n</blockquote></details>")
        self.assertEqual(pr_status.body_findings(body), 1)

    def test_a_duplicate_comments_section_repeats_earlier_comments(self):
        body = ("**Actionable comments posted: 0**\n\n<details>\n<summary>♻️ Duplicate comments (1)</summary><blockquote>\n"
                "`7-9`: _🧹 Nitpick_ **Still unpinned.**\n</blockquote></details>")
        self.assertEqual(pr_status.body_findings(body), 0)

    def test_an_item_whose_thread_link_is_far_from_its_start_is_counted(self):
        body = ("## Actionable comments\n<ol>\n<li><div>" + "x" * 400
                + "<a href=\"https://github.com/o/r/pull/7#discussion_r1\">see</a></div></li>\n</ol>")
        self.assertEqual(pr_status.body_findings(body), 1)

    def test_my_review_is_my_last_word_too(self):
        s = pr_status.summarize(node(reviews={"nodes": [
            review(bot("rabbit"), "COMMENTED", "2026-12-10T00:00:00Z", body="## Actionable comments\n1"),
            review(user("me"), "COMMENTED", "2026-12-11T00:00:00Z", body="answered")]}), NOW)
        self.assertEqual(s["bot_findings"], 0)

    def test_human_review_bodies_before_my_last_word_are_answered(self):
        s = pr_status.summarize(node(
            comments={"nodes": [comment(user("me"), "2026-12-11T00:00:00Z")]},
            reviews={"nodes": [review(user("rev"), "COMMENTED", "2026-12-10T00:00:00Z", body="question")]}), NOW)
        self.assertEqual(s["human_review_bodies"], 0)

    def test_bot_review_before_my_last_word_is_answered(self):
        s = pr_status.summarize(node(
            comments={"nodes": [comment(user("me"), "2026-12-11T00:00:00Z")]},
            reviews={"nodes": [review(bot("rabbit"), "COMMENTED", "2026-12-10T00:00:00Z",
                                      body="Outside diff range comments")]}), NOW)
        self.assertEqual(s["bot_findings"], 0)

    def test_standing_changes_request_is_listed_even_after_a_reply(self):
        s = pr_status.summarize(node(
            comments={"nodes": [comment(user("me"), "2026-12-12T00:00:00Z")]},
            reviews={"nodes": [review(user("rev"), "CHANGES_REQUESTED", "2026-12-10T00:00:00Z")]}), NOW)
        self.assertEqual(s["changes_requested"], ["rev"])

    def test_review_bodies_count_only_plain_comment_reviews(self):
        s = pr_status.summarize(node(reviews={"nodes": [
            review(user("rev"), "COMMENTED", "2026-12-10T00:00:00Z", body="question"),
            review(user("rev"), "COMMENTED", "2026-12-10T01:00:00Z", body="  "),
            review(user("lead"), "APPROVED", "2026-12-10T02:00:00Z", body="ship it"),
        ]}), NOW)
        self.assertEqual(s["human_review_bodies"], 1)

    def test_changes_request_superseded_by_approval_is_not_listed(self):
        s = pr_status.summarize(node(reviews={"nodes": [
            review(user("rev"), "CHANGES_REQUESTED", "2026-12-10T00:00:00Z"),
            review(user("rev"), "APPROVED", "2026-12-11T00:00:00Z"),
        ]}), NOW)
        self.assertEqual(s["changes_requested"], [])


class Overflow(unittest.TestCase):
    OVERFLOW = ("<!-- coderabbit-collapsed-overflow:v1:ab9eaf12:1 -->\n"
                "Review comments that did not fit the review summary (part 1/1)\n"
                "<!-- cr-comment:v1:01 --> One.\n<!-- cr-comment:v1:02 --> Two.\n")

    def test_findings_in_an_overflow_comment_after_my_last_word_are_unanswered(self):
        s = pr_status.summarize(node(comments={"nodes": [
            comment(user("me"), "2026-12-09T00:00:00Z"),
            comment(bot("coderabbitai"), "2026-12-10T00:00:00Z", body=self.OVERFLOW)]}), NOW)
        self.assertEqual(s["bot_findings"], 2)

    def test_an_overflow_comment_before_my_last_word_is_answered(self):
        s = pr_status.summarize(node(comments={"nodes": [
            comment(bot("coderabbitai"), "2026-12-10T00:00:00Z", body=self.OVERFLOW),
            comment(user("me"), "2026-12-11T00:00:00Z")]}), NOW)
        self.assertEqual(s["bot_findings"], 0)

    def test_a_human_quoting_an_overflow_comment_adds_no_findings(self):
        s = pr_status.summarize(node(comments={"nodes": [
            comment(user("rev"), "2026-12-10T00:00:00Z", body="> " + self.OVERFLOW)]}), NOW)
        self.assertEqual(s["bot_findings"], 0)

    def test_other_bot_comments_carry_no_findings(self):
        s = pr_status.summarize(node(comments={"nodes": [
            comment(bot("coderabbitai"), "2026-12-10T00:00:00Z", body="Walkthrough <!-- cr-comment:v1:01 -->")]}), NOW)
        self.assertEqual(s["bot_findings"], 0)


class Comments(unittest.TestCase):
    def test_human_comments_before_my_last_word_are_answered(self):
        s = pr_status.summarize(node(comments={"nodes": [
            comment(user("rev"), "2026-12-09T00:00:00Z"), comment(user("me"), "2026-12-10T00:00:00Z")]}), NOW)
        self.assertEqual(s["open_comments"], 0)

    def test_human_comment_after_my_last_word_is_unanswered_bot_comment_is_not(self):
        s = pr_status.summarize(node(comments={"nodes": [
            comment(user("me"), "2026-12-09T00:00:00Z"),
            comment(user("rev"), "2026-12-10T00:00:00Z"),
            comment(bot("rabbit"), "2026-12-10T00:00:00Z"),
        ]}), NOW)
        self.assertEqual(s["open_comments"], 1)

    PAUSED = ("@me CodeRabbit paused automatic reviews for this PR after reaching the reviewed commit limit. "
              "Later commits may go unreviewed while reviews are paused. "
              "Comment `@coderabbitai resume` to resume automatic reviews.")

    def test_paused_bot_reviews_are_noted(self):
        s = pr_status.summarize(node(comments={"nodes": [
            comment(bot("coderabbitai"), "2026-12-10T00:00:00Z", body=self.PAUSED)]}), NOW)
        self.assertTrue(s["bot_paused"])

    def test_a_later_resume_command_clears_the_pause(self):
        s = pr_status.summarize(node(comments={"nodes": [
            comment(bot("coderabbitai"), "2026-12-10T00:00:00Z", body=self.PAUSED),
            comment(user("me"), "2026-12-11T00:00:00Z", body="@CodeRabbitAI resume"),
        ]}), NOW)
        self.assertFalse(s["bot_paused"])

    def test_only_the_bot_pauses_reviews(self):
        self.assertFalse(pr_status.summarize(node(), NOW)["bot_paused"])
        s = pr_status.summarize(node(comments={"nodes": [
            comment(user("rev"), "2026-12-10T00:00:00Z", body="> " + self.PAUSED.split(". ")[0])]}), NOW)
        self.assertFalse(s["bot_paused"])

    def test_a_pause_after_the_last_resume_still_counts(self):
        s = pr_status.summarize(node(comments={"nodes": [
            comment(user("me"), "2026-12-09T00:00:00Z", body="@coderabbitai resume"),
            comment(bot("coderabbitai"), "2026-12-10T00:00:00Z", body=self.PAUSED),
        ]}), NOW)
        self.assertTrue(s["bot_paused"])


class Waiting(unittest.TestCase):
    def test_waiting_counts_from_the_last_human_review(self):
        s = pr_status.summarize(node(reviews={"nodes": [
            review(bot("rabbit"), "COMMENTED", "2026-12-14T00:00:00Z"),
            review(user("rev"), "COMMENTED", "2026-12-10T00:00:00Z", body="hi"),
        ]}), NOW)
        self.assertEqual((s["waiting_days"], s["waiting_since"]), (5, "review"))

    def test_my_own_review_does_not_end_the_wait(self):
        s = pr_status.summarize(node(reviews={"nodes": [review(user("me"), "COMMENTED", "2026-12-14T00:00:00Z", body="x")]}), NOW)
        self.assertEqual((s["waiting_days"], s["waiting_since"]), (14, "opened"))

    def test_without_a_human_review_waiting_counts_from_the_opening(self):
        s = pr_status.summarize(node(), NOW)
        self.assertEqual((s["waiting_days"], s["waiting_since"]), (14, "opened"))


class Approval(unittest.TestCase):
    def test_approval_on_an_older_commit_is_stale(self):
        s = pr_status.summarize(node(reviewDecision="APPROVED", reviews={"nodes": [
            review(user("rev"), "APPROVED", "2026-12-10T00:00:00Z", commit="b" * 40)]}), NOW)
        self.assertEqual(s["approval"], "stale")

    def test_an_approval_withdrawn_by_a_later_change_request_does_not_count(self):
        s = pr_status.summarize(node(reviewDecision="CHANGES_REQUESTED", reviews={"nodes": [
            review(user("old"), "APPROVED", "2026-12-09T00:00:00Z", commit="b" * 40),
            review(user("rev"), "APPROVED", "2026-12-10T00:00:00Z"),
            review(user("rev"), "CHANGES_REQUESTED", "2026-12-11T00:00:00Z"),
        ]}), NOW)
        self.assertEqual(s["approval"], "stale")

    def test_a_dismissed_approval_is_no_approval(self):
        s = pr_status.summarize(node(reviews={"nodes": [review(user("rev"), "DISMISSED", "2026-12-10T00:00:00Z")]}), NOW)
        self.assertIsNone(s["approval"])

    def test_a_decision_carried_by_a_bot_approval_is_not_called_stale(self):
        s = pr_status.summarize(node(reviewDecision="APPROVED", reviews={"nodes": [
            review(bot("github-actions"), "APPROVED", "2026-12-10T00:00:00Z")]}), NOW)
        self.assertIsNone(s["approval"])

    def test_approval_on_the_head_is_current(self):
        s = pr_status.summarize(node(reviewDecision="APPROVED", reviews={"nodes": [
            review(user("rev"), "APPROVED", "2026-12-10T00:00:00Z")]}), NOW)
        self.assertEqual(s["approval"], "head")


class Conflict(unittest.TestCase):
    def test_conflicting_or_dirty_is_a_conflict(self):
        self.assertTrue(pr_status.summarize(node(mergeable="CONFLICTING"), NOW)["conflict"])
        self.assertTrue(pr_status.summarize(node(mergeStateStatus="DIRTY"), NOW)["conflict"])
        self.assertFalse(pr_status.summarize(node(), NOW)["conflict"])

    def test_unknown_mergeability_is_reported_as_unknown(self):
        self.assertIsNone(pr_status.summarize(node(mergeable="UNKNOWN", mergeStateStatus="UNKNOWN"), NOW)["conflict"])


class Ci(unittest.TestCase):
    def test_an_expected_status_is_pending(self):
        s = pr_status.summarize(node(commits=checks(status("required", "EXPECTED"))), NOW)
        self.assertEqual(pr_status.cell_ci(s), "🟡 pending 1")

    def test_a_rerun_replaces_the_failed_attempt_of_the_same_check(self):
        s = pr_status.summarize(node(commits=checks(
            run("e2e", "FAILURE", started="2026-12-10T00:00:00Z"),
            run("e2e", None, status="IN_PROGRESS", started="2026-12-11T00:00:00Z"),
            run("lint", "SUCCESS"),
        )), NOW)
        self.assertEqual((s["ci_failing"], s["ci_pending"]), ([], ["e2e"]))

    def test_the_same_check_name_from_another_event_or_workflow_is_a_separate_check(self):
        s = pr_status.summarize(node(commits=checks(
            run("build", "FAILURE", started="2026-12-08T00:00:00Z"),
            run("build", "SKIPPED", started="2026-12-09T00:00:00Z", event="pull_request_review"),
            run("build", "SUCCESS", started="2026-12-09T00:00:00Z", workflow="release"),
            status("build", "PENDING", created="2026-12-11T00:00:00Z"),
        )), NOW)
        self.assertEqual((s["ci_failing"], s["ci_pending"], s["ci_total"]), (["build"], ["build"], 4))

    def test_a_name_failing_in_two_workflows_is_listed_once(self):
        s = pr_status.summarize(node(commits=checks(run("build", "FAILURE"), run("build", "FAILURE", workflow="release"))), NOW)
        self.assertEqual(s["ci_failing"], ["build"])

    def test_a_check_run_outside_actions_is_keyed_by_its_name_apart_from_commit_statuses(self):
        external = {"__typename": "CheckRun", "name": "DCO", "conclusion": "FAILURE",
                    "status": "COMPLETED", "startedAt": "2026-12-10T00:00:00Z", "checkSuite": {"workflowRun": None}}
        s = pr_status.summarize(node(commits=checks(external, status("DCO", "SUCCESS", created="2026-12-11T00:00:00Z"))), NOW)
        self.assertEqual(s["ci_failing"], ["DCO"])

    def test_failed_status_context_counts_as_failing(self):
        s = pr_status.summarize(node(commits=checks(status("DCO", "FAILURE"))), NOW)
        self.assertEqual(s["ci_failing"], ["DCO"])

    def test_timeouts_and_errors_count_as_failing(self):
        s = pr_status.summarize(node(commits=checks(run("e2e", "TIMED_OUT"), status("gate", "ERROR"))), NOW)
        self.assertEqual(s["ci_failing"], ["e2e", "gate"])

    def test_a_cancelled_or_stale_newest_run_is_not_green(self):
        for conclusion in ("CANCELLED", "STALE"):
            s = pr_status.summarize(node(commits=checks(run("e2e", conclusion), run("lint", "NEUTRAL"))), NOW)
            self.assertEqual(pr_status.cell_ci(s), "🔴 e2e", conclusion)


class State(unittest.TestCase):
    def test_a_pr_that_is_no_longer_open_says_so(self):
        s = pr_status.summarize(node(state="MERGED", mergeable="UNKNOWN", mergeStateStatus="UNKNOWN"), NOW)
        self.assertEqual(pr_status.cell_notes(s).split("; ")[0], "merged")
        self.assertNotIn("unknown", pr_status.render([("o/r", s)]))


class Render(unittest.TestCase):
    def test_the_unanswered_cell_names_each_kind_of_item(self):
        s = pr_status.summarize(node(reviews={"nodes": [
            review(bot("rabbit"), "COMMENTED", "2026-12-10T00:00:00Z", body="<!-- cr-comment:v1:1 --><!-- cr-comment:v1:2 -->"),
            review(user("rev"), "CHANGES_REQUESTED", "2026-12-10T00:00:00Z", body="fix")]}), NOW)
        self.assertEqual(pr_status.cell_unanswered(s), "changes requested: rev; bot findings outside threads: 2")

    def test_every_cell_is_escaped_so_a_row_keeps_its_cell_count(self):
        for base in (head_of(), head_of(3)):
            s = pr_status.summarize(node(baseRefName="feat|x", baseRef=base, commits=checks(run("build | linux", "FAILURE"))), NOW)
            header, _, row = pr_status.render([("o/r", s)]).splitlines()
            self.assertEqual(len(re.findall(r"(?<!\\)\|", row)), header.count("|"))

    def test_a_reviewer_without_a_login_or_slug_is_shown_by_type(self):
        s = pr_status.summarize(node(reviewRequests={"nodes": [
            {"requestedReviewer": {"__typename": "EnterpriseTeam"}}, {"requestedReviewer": None},
            {"requestedReviewer": {"__typename": "User", "login": "rev"}}]}), NOW)
        self.assertEqual(s["requested"], ["EnterpriseTeam", "rev"])

    def test_pipes_are_escaped_and_long_reviewer_lists_are_cut(self):
        s = pr_status.summarize(node(title="a | b", reviewRequests={"nodes": [
            {"requestedReviewer": {"login": n}} for n in ("d", "c", "b", "a")]}), NOW)
        table = pr_status.render([("o/r", s), ("o/r", {"number": 9, "error": "x | y"})])
        self.assertIn("a \\| b", table)
        self.assertIn("requested: a, b, c +1", table)
        self.assertIn("error: x \\| y", table)


def connection(nodes, cursor=None):
    return {"pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor}, "nodes": nodes}


def paged(pr):
    """`pr` as a first read returns it: every connection on a single page."""
    pr = json.loads(json.dumps(pr))
    for key in ("reviewRequests", "reviewThreads", "reviews", "comments"):
        pr[key] = connection(pr[key]["nodes"])
    for commit in pr["commits"]["nodes"]:
        rollup = commit["commit"]["statusCheckRollup"]
        if rollup:
            rollup["contexts"] = connection(rollup["contexts"]["nodes"])
    return pr


class FakeCli:
    """Answers the gh subcommands the script runs; a PR missing from `prs` reads as a plain open one."""

    def __init__(self, prs=None, listed=(), searched=(), current=None, broken=(), missing=(), teams=None, incomplete=(),
                 rate_limited=0):
        """`listed` answers a search in repo:, `searched` one in user:, as (repository, number, draft)."""
        self.prs, self.listed, self.searched, self.teams = prs or {}, listed, searched, teams or {}
        self.current, self.broken, self.missing, self.calls = current, broken, missing, []
        self.incomplete, self.rate_limited, self.searches = incomplete, rate_limited, []

    def fetched(self):
        reads = (dict(p.split("=", 1) for p in args[3::2]) for args in self.calls if args[:2] == ("api", "graphql"))
        return [f"{v['owner']}/{v['name']}#{v['number']}" for v in reads]

    def __call__(self, *args):
        self.calls.append(args)
        if args[:4] == ("api", "--method", "GET", "search/issues"):
            fields = dict(p.split("=", 1) for p in args[5::2])
            self.searches.append(fields)
            if self.rate_limited:
                self.rate_limited -= 1
                raise RuntimeError("gh: API rate limit exceeded for user ID 1. (HTTP 403)")
            kind, name, no_drafts = re.search(r"(repo|user):(\S+) is:pr is:open( draft:false)?$", fields["q"]).groups()
            if kind == "repo" and name in self.missing:
                raise RuntimeError("gh: Validation Failed (HTTP 422): The listed users and repositories cannot be searched")
            hits = [(r, n, d) for r, n, d in (self.listed if kind == "repo" else self.searched)
                    if (r if kind == "repo" else r.split("/")[0]).lower() == name.lower() and not (d and no_drafts)]
            size, page = int(fields["per_page"]), int(fields["page"])
            return json.dumps({"total_count": len(hits), "incomplete_results": page in self.incomplete, "items": [
                {"number": n, "draft": d, "repository_url": f"https://api.github.com/repos/{r}"}
                for r, n, d in hits[(page - 1) * size:page * size]]})
        if args[:2] == ("api", "--paginate"):
            team = args[2]
            if team not in self.teams:
                raise RuntimeError("gh: Not Found (HTTP 404)")
            return "".join(f"{login}\n" for login in self.teams[team])
        if args[:2] == ("repo", "view"):
            if args[2] in self.missing:
                raise RuntimeError(f"GraphQL: Could not resolve to a Repository with the name '{args[2]}'.")
            return json.dumps({"nameWithOwner": self.current if args[2] == "--json" else args[2]})
        v = dict(p.split("=", 1) for p in args[3::2])
        key = (f"{v['owner']}/{v['name']}", int(v["number"]))
        if key in self.broken:
            raise RuntimeError("gh: Could not resolve to a PullRequest")
        pr = paged(self.prs.get(key) or node(number=key[1]))
        return json.dumps({"data": {"repository": {"pullRequest": pr}}})


class Authors(unittest.TestCase):
    def test_everything_about_the_author_is_measured_against_each_prs_own_author(self):
        s = pr_status.summarize(node(
            author=user("alice"),
            reviews={"nodes": [review(user("alice"), "COMMENTED", "2026-12-09T00:00:00Z", body="mine"),
                               review(user("me"), "COMMENTED", "2026-12-11T00:00:00Z")]},
            comments={"nodes": [comment(user("me"), "2026-12-10T00:00:00Z"),
                                comment(user("alice"), "2026-12-12T00:00:00Z"),
                                comment(user("me"), "2026-12-13T00:00:00Z")]},
            reviewThreads={"nodes": [thread(user("alice"), "2026-12-12T00:00:00Z"), thread(user("me"), "2026-12-13T00:00:00Z")]}),
            NOW)
        self.assertEqual((s["author"], s["review"], s["open_comments"], s["open_threads"], s["waiting_since"]),
                         ("alice", "comment", 1, 1, "review"))

    def test_the_author_column_appears_only_when_rows_have_different_authors(self):
        one = [("o/r", pr_status.summarize(node(number=n), NOW)) for n in (1, 2)]
        self.assertNotIn("Author", pr_status.render(one))
        two = one + [("o/r", pr_status.summarize(node(number=3, author=bot("renovate")), NOW)), ("o/r", {"number": 4, "error": "x"})]
        lines = pr_status.render(two).splitlines()
        self.assertEqual(lines[0], "| PR | Title | Author | Waiting | Rev | CI | Conflict | Unanswered | Notes |")
        self.assertIn("| me |", lines[2])
        self.assertIn("| renovate |", lines[4])
        self.assertEqual({line.count(" | ") for line in lines}, {8})


class Main(unittest.TestCase):
    def run_main(self, fake, *argv):
        with mock.patch.object(pr_status, "gh", fake), mock.patch.object(pr_status.time, "sleep"), \
                mock.patch.object(sys, "argv", ["pr_status.py", *argv]), \
                mock.patch.object(sys, "stdout", io.StringIO()) as out:
            code = pr_status.main()
        return code, out.getvalue()

    def queries(self, *argv, teams=None):
        """The query part of the search each scan sent, in repo: and in user: order, "" for none."""
        fake = FakeCli(listed=[("o/r", 1, False)], searched=[("org/x", 2, False)], teams=teams)
        self.run_main(fake, "--repo", "o/r", "--org", "org", *argv)
        found = []
        for scope in ("repo:o/r", "user:org"):
            tail = f"{scope} is:pr is:open draft:false"
            found.append(next(f["q"] for f in fake.searches if f["q"].endswith(tail))[:-len(tail)].strip())
        return (*found, fake)

    def test_org_scan_skips_drafts(self):
        fake = FakeCli(searched=[("org/x", 1, False), ("org/x", 2, True)])
        self.run_main(fake, "--org", "org")
        self.assertEqual(fake.fetched(), ["org/x#1"])

    def test_without_an_author_or_a_search_the_scan_lists_my_prs(self):
        self.assertEqual(self.queries()[:2], ("author:@me", "author:@me"))

    def test_only_a_query_with_operators_or_parentheses_is_grouped(self):
        self.assertEqual(self.queries("--search", "author:a OR author:b")[:2], ("( author:a OR author:b )",) * 2)
        self.assertEqual(self.queries("--search", "(label:a)")[:2], ("( (label:a) )",) * 2)
        for search in ("label:a AND fix", "NOT label:b fix"):
            self.assertEqual(self.queries("--search", search)[:2], (f"( {search} )",) * 2)
        self.assertEqual(self.queries("--search", "-label:wip ORACLE")[:2], ("-label:wip ORACLE",) * 2)
        self.assertEqual(self.queries("--author", "a", "--search", "label:x")[:2], ("label:x author:a",) * 2)

    def test_an_author_is_a_search_for_that_author(self):
        self.assertEqual(self.queries("--author", "someone")[:2], ("author:someone", "author:someone"))

    def test_a_search_replaces_the_default_author(self):
        self.assertEqual(self.queries("--search", "-author:bot label:x")[:2], ("-author:bot label:x",) * 2)

    def test_an_empty_search_lists_every_author(self):
        for search in ("", "  "):
            repo, org, fake = self.queries("--search", search)
            self.assertEqual((repo, org), ("", ""))
            self.assertEqual(fake.fetched(), ["o/r#1", "org/x#2"])
        self.assertEqual(self.queries("--search", " ", "--author", "a")[:2], ("author:a",) * 2)

    def test_an_author_and_a_search_add_up_with_the_search_grouped(self):
        self.assertEqual(self.queries("--author", "a", "--search", "author:x OR label:bug")[:2],
                         ("( ( author:x OR label:bug ) author:a )",) * 2)

    def test_both_scans_send_the_search_word_for_word(self):
        search = '(label:a OR label:"x y") "fix: crash" won\'t'
        self.assertEqual(self.queries("--search", search)[:2], (f"( {search} )",) * 2)

    def test_every_search_sorts_the_newest_first_with_advanced_syntax(self):
        fake = self.queries()[2]
        self.assertEqual({(f["sort"], f["advanced_search"]) for f in fake.searches}, {("created", "true")})
        self.assertNotIn("order", fake.searches[0])

    def test_an_excluded_team_becomes_one_exclusion_per_member(self):
        repo, org, fake = self.queries("--search", "", "--exclude-team", "org/core", teams={"orgs/org/teams/core/members": ["a", "b"]})
        self.assertEqual((repo, org), ("-author:a -author:b",) * 2)
        self.assertEqual(len([c for c in fake.calls if c[:2] == ("api", "--paginate")]), 1)
        repo = self.queries("--search", "author:x OR author:a", "--exclude-team", "org/core",
                            teams={"orgs/org/teams/core/members": ["a"]})[0]
        self.assertEqual(repo, "( ( author:x OR author:a ) -author:a )")

    def test_an_unknown_team_stops_the_run(self):
        with mock.patch.object(sys, "stderr", io.StringIO()) as err:
            with self.assertRaises(SystemExit) as exit_:
                self.queries("--exclude-team", "org/nope")
        self.assertEqual(exit_.exception.code, 1)
        self.assertIn("org/nope", err.getvalue())

    def test_a_team_not_given_as_org_slash_team_is_a_usage_error(self):
        with mock.patch.object(sys, "stderr", io.StringIO()) as err, self.assertRaises(SystemExit) as exit_:
            self.run_main(FakeCli(), "--repo", "o/r", "--exclude-team", "core")
        self.assertEqual(exit_.exception.code, 2)
        self.assertIn("ORG/TEAM", err.getvalue())

    def test_explicit_prs_are_not_filtered_by_the_search(self):
        fake = FakeCli()
        self.run_main(fake, "o/r#5", "--search=-author:me")
        self.assertEqual(fake.fetched(), ["o/r#5"])

    def test_a_scan_past_the_discovery_limit_reads_the_newest_and_warns(self):
        limit = pr_status.DISCOVERY_LIMIT
        for count, scope, argv in ((limit + 1, "repo:o/r", ["--repo", "o/r"]), (limit + 1, "user:org", ["--org", "org"]),
                                   (limit, None, ["--repo", "o/r"])):
            entries = [("o/r" if scope != "user:org" else "org/x", n, False) for n in range(1, count + 1)]
            fake = FakeCli(listed=entries, searched=entries)
            with mock.patch.object(pr_status, "fetch", return_value=node()) as fetch, \
                    mock.patch.object(sys, "stderr", io.StringIO()) as err:
                self.run_main(fake, *argv)
            self.assertEqual((fetch.call_count, [f["page"] for f in fake.searches]), (limit, ["1", "2", "3"]), argv)
            if scope:
                self.assertIn(f"{limit + 1} open PRs match {scope}; only the newest {limit} are listed", err.getvalue())
            else:
                self.assertEqual(err.getvalue(), "")

    def test_a_short_page_ends_the_scan(self):
        fake = FakeCli(listed=[("o/r", n, False) for n in range(1, 151)])
        self.run_main(fake, "--repo", "o/r")
        self.assertEqual([f["page"] for f in fake.searches], ["1", "2"])

    def test_incomplete_search_results_are_reported_once(self):
        with mock.patch.object(pr_status, "fetch", return_value=node()), mock.patch.object(sys, "stderr", io.StringIO()) as err:
            self.run_main(FakeCli(listed=[("o/r", n, False) for n in range(1, 251)], incomplete=(1, 2)), "--repo", "o/r")
        self.assertEqual(err.getvalue().count("search for repo:o/r timed out"), 1)

    def test_drafts_are_left_out_inside_the_search_so_they_do_not_use_up_the_limit(self):
        fake = FakeCli(listed=[("o/r", 1, True), ("o/r", 2, False)])
        self.run_main(fake, "--repo", "o/r")
        self.assertTrue(fake.searches[0]["q"].endswith(" draft:false"))
        fake = FakeCli(listed=[("o/r", 1, True), ("o/r", 2, False)])
        self.run_main(fake, "--repo", "o/r", "--include-drafts")
        self.assertNotIn("draft:", fake.searches[0]["q"])
        self.assertEqual(fake.fetched(), ["o/r#1", "o/r#2"])

    def test_a_spent_search_rate_limit_is_waited_out(self):
        fake = FakeCli(listed=[("o/r", 1, False)], rate_limited=2)
        with mock.patch.object(pr_status.time, "sleep") as sleep, mock.patch.object(sys, "stderr", io.StringIO()) as err:
            with mock.patch.object(pr_status, "gh", fake), mock.patch.object(sys, "argv", ["pr_status.py", "--repo", "o/r"]), \
                    mock.patch.object(sys, "stdout", io.StringIO()):
                pr_status.main()
        self.assertEqual([c.args for c in sleep.call_args_list], [(60,), (60,)])
        self.assertEqual(fake.fetched(), ["o/r#1"])
        self.assertIn("rate limit", err.getvalue())
        with mock.patch.object(sys, "stderr", io.StringIO()) as err, self.assertRaises(SystemExit) as exit_:
            self.run_main(FakeCli(listed=[("o/r", 1, False)], rate_limited=3), "--repo", "o/r")
        self.assertEqual(exit_.exception.code, 1)
        self.assertIn("API rate limit exceeded", err.getvalue())

    def test_drafts_found_by_a_scan_are_skipped_unless_asked_for(self):
        listed = [("o/r", 1, False), ("o/r", 2, True)]
        fake = FakeCli(listed=listed)
        self.run_main(fake, "--repo", "o/r")
        self.assertEqual(fake.fetched(), ["o/r#1"])
        fake = FakeCli(listed=listed)
        self.run_main(fake, "--repo", "o/r", "--include-drafts")
        self.assertEqual(fake.fetched(), ["o/r#1", "o/r#2"])

    def test_with_explicit_prs_repo_only_names_bare_numbers_and_is_not_scanned(self):
        fake = FakeCli(listed=[("a/b", 1, False)], searched=[("org/x", 3, False)])
        self.run_main(fake, "--repo", "a/b", "5", "c/d#9", "--org", "org")
        self.assertEqual(fake.fetched(), ["a/b#5", "c/d#9", "org/x#3"])
        self.assertEqual([f["q"] for f in fake.searches], ["author:@me user:org is:pr is:open draft:false"])

    def test_without_a_scope_the_current_repository_is_scanned(self):
        fake = FakeCli(listed=[("o/here", 4, False)], current="o/here")
        self.run_main(fake)
        self.assertEqual(fake.fetched(), ["o/here#4"])

    def test_a_scan_that_finds_nothing_does_not_fall_back_to_the_current_repository(self):
        for argv in (["--repo", "o/empty"], ["--org", "nobody"], ["--repo", "o/drafts"]):
            fake = FakeCli(listed=[("o/here", 4, False), ("o/drafts", 5, True)], current="o/here")
            self.run_main(fake, *argv)
            self.assertEqual(fake.fetched(), [], argv)
            self.assertNotIn(("repo", "view", "--json", "nameWithOwner"), fake.calls, argv)

    def test_a_mistyped_repository_is_an_error_not_an_empty_scan(self):
        fake = FakeCli(missing=["o/typo"])
        with mock.patch.object(sys, "stderr", io.StringIO()) as err:
            with self.assertRaises(SystemExit) as exit_:
                self.run_main(fake, "--repo", "o/typo", "--search=")
        self.assertEqual(exit_.exception.code, 1)
        self.assertIn("cannot be searched", err.getvalue())
        self.assertEqual(len(fake.searches), 1)

    def test_a_scan_does_not_look_the_repository_up_separately(self):
        fake = FakeCli(listed=[("o/r", 1, False)])
        self.run_main(fake, "--repo", "o/r")
        self.assertFalse([c for c in fake.calls if c[:2] == ("repo", "view")])

    def test_a_failed_scan_is_an_error_exit_not_a_traceback(self):
        with mock.patch.object(pr_status, "discover", side_effect=RuntimeError("Could not resolve to a Repository")), \
                mock.patch.object(sys, "stderr", io.StringIO()) as err:
            with self.assertRaises(SystemExit) as exit_:
                self.run_main(FakeCli(), "--repo", "o/typo")
        self.assertEqual(exit_.exception.code, 1)
        self.assertIn("Could not resolve to a Repository", err.getvalue())

    def test_repository_names_match_regardless_of_case(self):
        fake = FakeCli(listed=[("org/repo", 1, False), ("org/repo", 2, False)],
                       searched=[("Org/Repo", 1, False), ("Org/Repo", 2, False)])
        self.run_main(fake, "--repo", "org/repo", "--org", "Org", "--exclude", "ORG/REPO#2")
        self.assertEqual(fake.fetched(), ["org/repo#1"])

    def test_unknown_mergeability_is_read_again_only_for_an_open_pr(self):
        fake = FakeCli(prs={("o/r", 1): node(number=1, mergeable="UNKNOWN"),
                            ("o/r", 2): node(number=2, state="MERGED", mergeable="UNKNOWN")})
        self.run_main(fake, "o/r#1", "o/r#2")
        self.assertEqual(fake.fetched(), ["o/r#1", "o/r#1", "o/r#2"])

    def test_json_output_carries_the_summary_and_the_repository(self):
        code, out = self.run_main(FakeCli(prs={("o/r", 1): node(number=1)}), "o/r#1", "--format", "json")
        rows = json.loads(out)
        self.assertEqual((code, len(rows), rows[0]["repo"], rows[0]["number"], rows[0]["state"]), (0, 1, "o/r", 1, "OPEN"))
        self.assertEqual({k: rows[0][k] for k in ("review", "base", "stack", "stack_position", "stack_size", "parent", "author")},
                         {"review": "n/a", "base": "main", "stack": None, "stack_position": None, "stack_size": None,
                          "parent": None, "author": "me"})

    def test_json_rows_come_in_table_order(self):
        fake = FakeCli(prs={("o/r", 1): node(number=1, baseRefName="a", baseRef=head_of(2)), ("o/r", 2): node(number=2)})
        rows = json.loads(self.run_main(fake, "o/r#1", "o/r#2", "--format", "json")[1])
        self.assertEqual([r["number"] for r in rows], [2, 1])

    def test_a_failed_read_becomes_an_error_row_and_a_failing_exit(self):
        code, out = self.run_main(FakeCli(broken=[("o/r", 2)]), "o/r#1", "o/r#2")
        self.assertEqual(code, 1)
        self.assertIn("| o/r#2 | error: gh: Could not resolve to a PullRequest |", out)
        self.assertEqual(self.run_main(FakeCli(), "o/r#1")[0], 0)

    def test_output_gh_could_not_decode_is_an_error_row_too(self):
        with mock.patch.object(pr_status, "fetch", side_effect=ValueError("Expecting value: line 1")):
            code, out = self.run_main(FakeCli(), "o/r#1")
        self.assertEqual(code, 1)
        self.assertIn("error: Expecting value: line 1", out)


def head_of(*numbers, elsewhere=()):
    """A base ref that is the head branch of the given open PRs, first those into other repositories."""
    nodes = [{"number": n, "isCrossRepository": True} for n in elsewhere]
    return {"associatedPullRequests": {"nodes": nodes + [{"number": n, "isCrossRepository": False} for n in numbers]}}


def stacked(number, position, size, stack=50, base="main", parent=None, **over):
    return node(number=number, baseRefName=base, baseRef=head_of(parent) if parent else head_of(),
                stack={"number": stack, "size": size}, stackEntry={"position": position}, **over)


def native(number, server="https://github.com"):
    return f"[{number}]({server}/o/r/stack/{number})"


def manual(number):
    return f"[#{number}](https://github.com/o/r/pull/{number})"


class Stacks(unittest.TestCase):
    def stack_cells(self, *nodes):
        header, _, *lines = pr_status.render([("o/r", pr_status.summarize(n, NOW)) for n in nodes]).splitlines()
        column = header.split(" | ").index("Stack")
        return [line.split(" | ")[column] for line in lines]

    def test_base_other_than_the_default_branch_is_noted(self):
        self.assertEqual(pr_status.summarize(node(baseRefName="feat/parent"), NOW)["stacked_on"], "feat/parent")
        self.assertIsNone(pr_status.summarize(node(), NOW)["stacked_on"])

    def test_a_native_stack_keeps_its_number_position_and_parent_in_the_data(self):
        s = pr_status.summarize(stacked(5600, 4, 4, stack=5601, base="feat/a", parent=5594), NOW)
        self.assertEqual((s["stack"], s["stack_position"], s["stack_size"], s["parent"]), (5601, 4, 4, 5594))

    def test_every_row_of_a_native_stack_shows_only_its_number(self):
        self.assertEqual(self.stack_cells(stacked(5594, 3, 4, stack=5601),
                                          stacked(5600, 4, 4, stack=5601, base="feat/a", parent=5594)), [native(5601)] * 2)

    def test_a_pr_on_the_branch_of_another_open_pr_is_a_manual_stack(self):
        s = pr_status.summarize(node(baseRefName="feat/a", baseRef=head_of(12)), NOW)
        self.assertEqual((s["stack"], s["parent"]), (None, 12))
        self.assertEqual(self.stack_cells(node(baseRefName="feat/a", baseRef=head_of(12))), [manual(12)])
        self.assertNotIn("base", pr_status.cell_notes(s))

    def test_a_base_branch_without_an_open_pr_is_not_a_stack(self):
        s = pr_status.summarize(node(baseRefName="release-1.2", baseRef=head_of()), NOW)
        self.assertIsNone(s["parent"])
        self.assertEqual(self.stack_cells(node(baseRefName="release-1.2", baseRef=head_of()), stacked(8, 1, 2)), ["—", native(50)])
        self.assertIn("base release-1.2", pr_status.cell_notes(s))

    def test_a_native_stack_on_a_branch_without_an_open_pr_keeps_its_base_in_notes(self):
        self.assertIn("base release-1.2", pr_status.cell_notes(pr_status.summarize(stacked(8, 1, 2, base="release-1.2"), NOW)))

    def test_an_open_pr_into_another_repository_is_not_a_parent(self):
        s = pr_status.summarize(node(baseRefName="release-1.2", baseRef=head_of(elsewhere=[5])), NOW)
        self.assertIsNone(s["parent"])
        self.assertIn("base release-1.2", pr_status.cell_notes(s))
        self.assertEqual(pr_status.summarize(node(baseRefName="feat/a", baseRef=head_of(12, elsewhere=[5])), NOW)["parent"], 12)

    def test_an_open_pr_from_the_default_branch_is_not_a_parent(self):
        s = pr_status.summarize(node(baseRef=head_of(3)), NOW)
        self.assertIsNone(s["parent"])

    def test_the_stack_column_appears_only_when_a_row_is_stacked(self):
        plain = pr_status.summarize(node(), NOW)
        self.assertEqual(pr_status.render([("o/r", plain)]).splitlines()[0],
                         "| PR | Title | Waiting | Rev | CI | Conflict | Unanswered | Notes |")
        rows = [("o/r", plain), ("o/r", pr_status.summarize(stacked(8, 1, 2), NOW)), ("o/r", {"number": 9, "error": "x"})]
        lines = pr_status.render(rows).splitlines()
        self.assertEqual(lines[0], "| PR | Title | Stack | Waiting | Rev | CI | Conflict | Unanswered | Notes |")
        self.assertEqual({line.count(" | ") for line in lines}, {8})
        self.assertIn("| — |", lines[2])

    def test_every_row_of_a_manual_stack_shows_its_lowest_pr_once_a_pr_above_it_is_listed(self):
        self.assertEqual(self.stack_cells(node(number=1), node(number=2, baseRefName="feat/a", baseRef=head_of(1)),
                                          node(number=3, baseRefName="feat/b", baseRef=head_of(2))), [manual(1)] * 3)
        self.assertNotIn("Stack", pr_status.render([("o/r", pr_status.summarize(node(number=1), NOW))]))

    def test_a_manual_stack_on_an_open_pr_outside_the_table_shows_that_pr(self):
        self.assertEqual(self.stack_cells(node(number=2, baseRefName="feat/a", baseRef=head_of(1)),
                                          node(number=3, baseRefName="feat/b", baseRef=head_of(2))), [manual(1)] * 2)

    def test_a_manual_pr_on_top_of_a_native_stack_shows_the_native_number(self):
        self.assertEqual(self.stack_cells(stacked(14, 1, 2), stacked(11, 2, 2, parent=14, base="feat/a"),
                                          node(number=10, baseRefName="feat/b", baseRef=head_of(11))), [native(50)] * 3)

    def test_a_native_stack_on_a_listed_plain_pr_leaves_that_pr_a_label_of_its_own(self):
        self.assertEqual(self.stack_cells(node(number=5), stacked(8, 1, 1, base="feat/a", parent=5)), [manual(5), native(50)])

    def test_the_stack_link_points_at_the_server_the_pr_lives_on(self):
        self.assertEqual(self.stack_cells(stacked(8, 1, 2, url="https://ghe.example.com/o/r/pull/8")),
                         [native(50, server="https://ghe.example.com")])
        self.assertEqual(self.stack_cells(node(number=1, url="https://ghe.example.com/o/r/pull/1"),
                                          node(number=2, baseRefName="feat/a", baseRef=head_of(1),
                                               url="https://ghe.example.com/o/r/pull/2")),
                         ["[#1](https://ghe.example.com/o/r/pull/1)"] * 2)

    def test_the_bottom_of_a_manual_stack_on_another_branch_keeps_its_base_in_notes(self):
        bottom = pr_status.summarize(node(number=1, baseRefName="release-1.2", baseRef=head_of()), NOW)
        top = pr_status.summarize(node(number=2, baseRefName="feat/a", baseRef=head_of(1)), NOW)
        _, _, bottom_row, top_row = pr_status.render([("o/r", bottom), ("o/r", top)]).splitlines()
        self.assertIn(f"| {manual(1)} |", bottom_row)
        self.assertIn("base release-1.2", bottom_row)
        self.assertNotIn("base", top_row)


class Order(unittest.TestCase):
    def numbers(self, *nodes):
        rows = [("o/r", pr_status.summarize(n, NOW)) for n in nodes]
        return [s["number"] for _, s in pr_status.stack_order(rows)]

    def test_a_native_stack_runs_from_the_trunk_up_where_its_first_pr_stands(self):
        self.assertEqual(self.numbers(node(number=10), stacked(11, 2, 2, parent=14, base="feat/a"),
                                      node(number=12), stacked(14, 1, 2)), [10, 14, 11, 12])

    def test_a_manual_stack_is_ordered_by_its_chain_of_bases(self):
        self.assertEqual(self.numbers(node(number=20, baseRefName="b", baseRef=head_of(21)), node(number=21, baseRefName="a",
                                      baseRef=head_of(23)), node(number=22), node(number=23)), [23, 21, 20, 22])

    def test_a_manual_pr_on_top_of_a_native_stack_comes_after_its_top(self):
        self.assertEqual(self.numbers(node(number=10, baseRefName="feat/b", baseRef=head_of(11)),
                                      stacked(11, 2, 2, parent=14, base="feat/a"), stacked(14, 1, 2)), [14, 11, 10])

    def test_prs_on_the_same_open_pr_outside_the_table_stay_together(self):
        self.assertEqual(self.numbers(node(number=5, baseRefName="feat/a", baseRef=head_of(1)), node(number=6),
                                      node(number=7, baseRefName="feat/a", baseRef=head_of(1))), [5, 7, 6])

    def test_a_manual_stack_missing_a_middle_pr_is_two_groups_named_after_their_lowest_prs(self):
        rows = [("o/r", pr_status.summarize(n, NOW)) for n in (
            node(number=30), node(number=31, baseRefName="a", baseRef=head_of(30)), node(number=40),
            node(number=33, baseRefName="c", baseRef=head_of(32)))]
        table = pr_status.render(pr_status.stack_order(rows)).splitlines()[2:]
        self.assertEqual([line.split(" | ")[2] for line in table], [manual(30), manual(30), "—", manual(32)])

    def test_a_stack_with_a_member_missing_from_the_table_stays_together(self):
        self.assertEqual(self.numbers(stacked(30, 1, 3), node(number=31), stacked(33, 3, 3, parent=32, base="feat/b")),
                         [30, 33, 31])

    def test_bases_that_point_at_each_other_do_not_loop(self):
        self.assertEqual(self.numbers(node(number=1, baseRefName="b", baseRef=head_of(2)),
                                      node(number=2, baseRefName="a", baseRef=head_of(1))), [1, 2])

    def test_the_same_numbers_in_two_repositories_are_different_stacks(self):
        rows = [("o/a", pr_status.summarize(stacked(1, 2, 2, parent=2, base="x"), NOW)),
                ("o/b", pr_status.summarize(node(number=3), NOW)),
                ("o/b", pr_status.summarize(stacked(2, 1, 2), NOW))]
        self.assertEqual([(r, s["number"]) for r, s in pr_status.stack_order(rows)], [("o/a", 1), ("o/b", 3), ("o/b", 2)])

    def test_error_rows_keep_their_place(self):
        rows = [("o/r", {"number": 1, "error": "x"}), ("o/r", pr_status.summarize(node(number=2), NOW))]
        self.assertEqual(pr_status.stack_order(rows), rows)


class ReviewState(unittest.TestCase):
    def state(self, *reviews, **over):
        s = pr_status.summarize(node(reviews={"nodes": list(reviews)}, **over), NOW)
        return s["review"], pr_status.cell_review(s)

    def test_bot_reviews_and_my_own_reviews_leave_the_state_na(self):
        self.assertEqual(self.state(), ("n/a", "➖"))
        self.assertEqual(self.state(review(bot("rabbit"), "COMMENTED", "2026-12-10T00:00:00Z", body="x"),
                                    review(bot("rabbit"), "APPROVED", "2026-12-10T01:00:00Z"),
                                    review(bot("rabbit"), "CHANGES_REQUESTED", "2026-12-10T02:00:00Z"),
                                    review(user("me"), "COMMENTED", "2026-12-11T00:00:00Z", body="y")), ("n/a", "➖"))

    def test_an_approval_on_the_head_is_ok(self):
        self.assertEqual(self.state(review(user("rev"), "APPROVED", "2026-12-10T00:00:00Z")), ("ok", "✅"))

    def test_an_approval_on_an_older_commit_says_so(self):
        self.assertEqual(self.state(review(user("rev"), "APPROVED", "2026-12-10T00:00:00Z", commit="b" * 40)),
                         ("ok", "✓"))

    def test_a_standing_change_request_outweighs_approvals(self):
        self.assertEqual(self.state(review(user("lead"), "APPROVED", "2026-12-10T00:00:00Z"),
                                    review(user("rev"), "CHANGES_REQUESTED", "2026-12-11T00:00:00Z")), ("not ok", "❌"))

    def test_plain_comment_reviews_are_comment_even_without_a_body(self):
        self.assertEqual(self.state(review(user("rev"), "COMMENTED", "2026-12-10T00:00:00Z")), ("comment", "💬"))

    def test_a_dismissed_approval_leaves_a_review_but_no_approval(self):
        s = pr_status.summarize(node(reviews={"nodes": [
            review(user("rev"), "APPROVED", "2026-12-10T00:00:00Z", commit="b" * 40),
            review(user("rev"), "DISMISSED", "2026-12-11T00:00:00Z")]}), NOW)
        self.assertEqual((s["approval"], s["review"]), (None, "comment"))


class Notes(unittest.TestCase):
    def notes(self, *reviews, **over):
        return pr_status.cell_notes(pr_status.summarize(node(reviews={"nodes": list(reviews)}, **over), NOW))

    def test_a_github_decision_that_matches_the_review_column_is_left_out(self):
        self.assertEqual(self.notes(review(user("rev"), "APPROVED", "2026-12-10T00:00:00Z", commit="b" * 40),
                                    reviewDecision="APPROVED"), "—")
        self.assertEqual(self.notes(review(user("rev"), "CHANGES_REQUESTED", "2026-12-10T00:00:00Z"),
                                    reviewDecision="CHANGES_REQUESTED"), "—")
        self.assertEqual(self.notes(review(user("rev"), "COMMENTED", "2026-12-10T00:00:00Z")), "—")
        self.assertEqual(self.notes(reviewDecision=None), "—")

    def test_a_github_decision_that_disagrees_with_the_review_column_is_noted(self):
        self.assertEqual(self.notes(review(user("rev"), "APPROVED", "2026-12-10T00:00:00Z")), "REVIEW_REQUIRED")
        self.assertEqual(self.notes(review(bot("ci"), "APPROVED", "2026-12-10T00:00:00Z"), reviewDecision="APPROVED"),
                         "APPROVED")

    def test_draft_and_paused_bot_reviews_are_noted(self):
        self.assertEqual(self.notes(isDraft=True, comments={"nodes": [
            comment(bot("coderabbitai"), "2026-12-10T00:00:00Z", body=Comments.PAUSED)]}), "draft; bot reviews paused")


class FakeGh:
    """Answers `gh api graphql` with the first read, then with queued later pages."""

    def __init__(self, first, pages=()):
        self.first, self.pages, self.calls = first, list(pages), []

    def __call__(self, *args):
        variables = {}
        for flag, pair in zip(args[2::2], args[3::2]):
            key, value = pair.split("=", 1)
            variables[key] = (flag, value)
        self.calls.append(variables)
        data = self.first if "after" not in variables else self.pages.pop(0)
        return json.dumps({"data": {"repository": data}})


class Fetch(unittest.TestCase):
    def setUp(self):
        self.real_gh = pr_status.gh

    def tearDown(self):
        pr_status.gh = self.real_gh

    def first_read(self, **over):
        pr = node(**{key: connection([]) for key in ("reviewRequests", "reviewThreads", "reviews", "comments")})
        pr["commits"] = {"nodes": [{"commit": {"statusCheckRollup": None}}]}
        pr.update(over)
        return {"pullRequest": pr}

    def test_later_pages_of_a_connection_are_read_and_appended(self):
        fake = FakeGh(self.first_read(reviewThreads=connection([thread(user("rev"), "2026-12-10T00:00:00Z")], "t1")),
                      [{"pullRequest": {"reviewThreads": connection([thread(user("rev"), "2026-12-11T00:00:00Z")])}}])
        pr_status.gh = fake
        pr = pr_status.fetch("o/r", 7)
        self.assertEqual(len(pr["reviewThreads"]["nodes"]), 2)
        self.assertEqual(fake.calls[1]["after"], ("--raw-field", "t1"))
        self.assertIn("reviewThreads(first: 100, after: $after)", fake.calls[1]["query"][1])

    def test_later_pages_of_checks_are_read_from_the_head_commit(self):
        first = self.first_read(commits=checks())
        first["pullRequest"]["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"] = connection(
            [run("lint", "SUCCESS")], "c1")
        fake = FakeGh(first, [{"object": {"statusCheckRollup": {"contexts": connection([run("e2e", "FAILURE")])}}}])
        pr_status.gh = fake
        pr = pr_status.fetch("o/r", 7)
        self.assertEqual(pr_status.summarize(pr, NOW)["ci_failing"], ["e2e"])
        self.assertEqual(fake.calls[1]["head"], ("--raw-field", HEAD))
        self.assertIn("object(oid: $head)", fake.calls[1]["query"][1])

    def test_a_single_page_costs_one_call(self):
        fake = FakeGh(self.first_read())
        pr_status.gh = fake
        pr_status.fetch("o/r", 7)
        self.assertEqual(len(fake.calls), 1)

    def test_a_server_without_stacks_is_read_without_the_stack_fields_from_then_on(self):
        attempts = []

        class OldServer(FakeGh):
            def __call__(self, *args):
                attempts.append("stackEntry" in args[3])
                if attempts[-1]:
                    raise RuntimeError("gh: Field 'stack' doesn't exist on type 'PullRequest'")
                return super().__call__(*args)

        pr_status.gh = OldServer(self.first_read())
        with mock.patch.object(pr_status, "STACK_FIELDS", pr_status.STACK_FIELDS):
            pr = pr_status.fetch("o/r", 7)
            pr_status.fetch("o/r", 8)
        self.assertEqual(attempts, [True, False, False])
        self.assertEqual((pr_status.summarize(pr, NOW)["stack"], pr_status.summarize(pr, NOW)["parent"]), (None, None))

    def test_other_read_errors_are_not_taken_for_a_server_without_stacks(self):
        def broken(*args):
            raise RuntimeError("gh: Field 'stackSize' doesn't exist on type 'PullRequest'")

        pr_status.gh = broken
        with mock.patch.object(pr_status, "STACK_FIELDS", pr_status.STACK_FIELDS):
            with self.assertRaises(RuntimeError):
                pr_status.fetch("o/r", 7)
            self.assertIn("stackEntry", pr_status.first_query())

    def test_string_variables_are_not_typed_by_gh(self):
        fake = FakeGh(self.first_read())
        pr_status.gh = fake
        pr_status.fetch("1234/5678", 7)
        self.assertEqual(fake.calls[0]["query"][0], "--raw-field")
        self.assertEqual(fake.calls[0]["owner"], ("--raw-field", "1234"))
        self.assertEqual(fake.calls[0]["name"], ("--raw-field", "5678"))
        self.assertEqual(fake.calls[0]["number"], ("--field", "7"))


class Refs(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("GH_HOST", None)

    def test_pr_references_in_every_accepted_form(self):
        self.assertEqual(pr_status.parse_ref("o/r#5", None), ("o/r", 5))
        self.assertEqual(pr_status.parse_ref("https://github.com/o/r/pull/5", None), ("o/r", 5))
        self.assertEqual(pr_status.parse_ref("https://github.com/o/r/pull/5/files", None), ("o/r", 5))
        self.assertEqual(pr_status.parse_ref("https://github.com/o/r/pull/5#issuecomment-1", None), ("o/r", 5))
        self.assertEqual(pr_status.parse_ref("5", "o/r"), ("o/r", 5))
        with self.assertRaises(ValueError):
            pr_status.parse_ref("5", None)
        with self.assertRaises(ValueError):
            pr_status.parse_ref("https://github.com/o/r/pull/5abc", None)

    def test_a_url_on_the_gh_host_is_accepted(self):
        self.assertEqual(pr_status.parse_ref("https://GitHub.com/o/r/pull/5", None), ("o/r", 5))
        os.environ["GH_HOST"] = "GHE.example.com"
        self.assertEqual(pr_status.parse_ref("https://ghe.example.com/o/r/pull/5", None), ("o/r", 5))

    def test_a_url_on_a_host_gh_does_not_target_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "GH_HOST"):
            pr_status.parse_ref("https://ghe.example.com/o/r/pull/5", None)
        os.environ["GH_HOST"] = "ghe.example.com"
        with self.assertRaisesRegex(ValueError, "GH_HOST"):
            pr_status.parse_ref("https://github.com/o/r/pull/5", None)

    def test_a_rest_error_keeps_the_reason_from_its_body(self):
        body = json.dumps({"message": "Validation Failed", "errors": [{"message": "The listed users cannot be searched"}]})
        failed = mock.Mock(returncode=1, stderr="gh: Validation Failed (HTTP 422)\n", stdout=body)
        with mock.patch.object(pr_status.subprocess, "run", return_value=failed):
            with self.assertRaisesRegex(RuntimeError, r"^gh: Validation Failed \(HTTP 422\): The listed users cannot be searched$"):
                pr_status.gh("api", "search/issues")
        same = mock.Mock(returncode=1, stderr="gh: Field 'x' doesn't exist\n", stdout=json.dumps({"errors": [{"message": "Field 'x' doesn't exist"}]}))
        with mock.patch.object(pr_status.subprocess, "run", return_value=same):
            with self.assertRaisesRegex(RuntimeError, r"^gh: Field 'x' doesn't exist$"):
                pr_status.gh("api", "graphql")

    def test_an_error_without_reasons_in_its_body_is_reported_as_gh_printed_it(self):
        for stdout in ("", '{"message": "Not Found"}', "not json"):
            failed = mock.Mock(returncode=1, stderr="gh: Not Found (HTTP 404)\n", stdout=stdout)
            with mock.patch.object(pr_status.subprocess, "run", return_value=failed):
                with self.assertRaisesRegex(RuntimeError, r"^gh: Not Found \(HTTP 404\)$"):
                    pr_status.gh("api", "orgs/o/teams/t/members")

    def test_gh_is_pinned_to_the_host_urls_are_checked_against(self):
        with mock.patch.object(pr_status.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="")) as run:
            pr_status.gh("api", "user")
            self.assertEqual(run.call_args.kwargs["env"]["GH_HOST"], "github.com")
            os.environ["GH_HOST"] = "ghe.example.com"
            pr_status.gh("api", "user")
            self.assertEqual(run.call_args.kwargs["env"]["GH_HOST"], "ghe.example.com")

    def test_an_unparsable_reference_is_a_usage_error(self):
        for argv in (["not-a-ref"], ["o/r#1", "--exclude", "not-a-ref"]):
            with mock.patch.object(sys, "argv", ["pr_status.py", *argv]), \
                    mock.patch.object(sys, "stderr", io.StringIO()) as err:
                with self.assertRaises(SystemExit) as exit_:
                    pr_status.main()
            self.assertEqual(exit_.exception.code, 2)
            self.assertIn("cannot parse PR reference: not-a-ref", err.getvalue())


if __name__ == "__main__":
    unittest.main()
