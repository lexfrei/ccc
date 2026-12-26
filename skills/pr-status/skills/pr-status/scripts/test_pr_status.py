"""Runnable with pytest or directly: python3 test_pr_status.py"""

from __future__ import annotations

import datetime
import io
import itertools
import json
import os
import random
import re
import runpy
import subprocess
import sys
import time
import unittest
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from typing import ClassVar
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))

import pr_status
from pr_status import ErrorRow, Summary

Raw = dict[str, object]

NOW: datetime.datetime = datetime.datetime.fromisoformat("2026-12-15T12:00:00+00:00")
HEAD: str = "a" * 40


def user(login: str) -> Raw:
    return {"login": login, "__typename": "User"}


def bot(login: str) -> Raw:
    return {"login": login, "__typename": "Bot"}


def connection(nodes: object, cursor: str | None = None) -> Raw:
    return {"pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor}, "nodes": nodes}


def node(**over: object) -> Raw:
    """A PR as gh prints it; a connection given without `pageInfo` is a single page."""
    base: Raw = {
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
        "baseRef": None,
        "stack": None,
        "stackEntry": None,
        "reviewRequests": {"nodes": []},
        "reviewThreads": {"nodes": []},
        "reviews": {"nodes": []},
        "comments": {"nodes": []},
        "commits": {"nodes": [{"commit": {"statusCheckRollup": None}}]},
    }
    base.update(over)
    for name in pr_status.PR_CONNECTIONS:
        given = base[name]
        if isinstance(given, dict):
            base[name] = {**connection([]), **given}
    return base


def summarize(raw: Raw, now: datetime.datetime = NOW) -> Summary:
    """The row of a PR read in one call."""

    def no_page(name: str, after: str) -> pr_status.Json:
        raise AssertionError(f"another page of {name} was asked for")

    return pr_status.summarize(pr_status._pull_request(pr_status.Json(raw), no_page), now)


def thread(author: Raw, at: str, resolved: bool = False) -> Raw:
    said = {"author": author, "createdAt": at, "state": "SUBMITTED"}
    return {"isResolved": resolved, "comments": {"nodes": [said]}}


def review(author: Raw, state: str, at: str, body: str = "", commit: str = HEAD) -> Raw:
    return {
        "author": author,
        "state": state,
        "submittedAt": at,
        "body": body,
        "commit": {"oid": commit},
    }


def comment(author: Raw, at: str, body: str = "x") -> Raw:
    return {"author": author, "createdAt": at, "body": body}


def checks(*contexts: object) -> Raw:
    rollup = {"contexts": connection(list(contexts))}
    return {"nodes": [{"commit": {"statusCheckRollup": rollup}}]}


def run(
    name: str,
    conclusion: str | None,
    status: str = "COMPLETED",
    started: str = "2026-12-10T00:00:00Z",
    event: str = "pull_request",
    workflow: str = "ci",
) -> Raw:
    return {
        "__typename": "CheckRun",
        "name": name,
        "conclusion": conclusion,
        "status": status,
        "startedAt": started,
        "checkSuite": {"workflowRun": {"event": event, "workflow": {"name": workflow}}},
    }


def status(context: str, state: str, created: str = "2026-12-10T00:00:00Z") -> Raw:
    return {"__typename": "StatusContext", "context": context, "state": state, "createdAt": created}


class Threads(unittest.TestCase):
    def test_counts_only_unresolved_threads_where_someone_else_spoke_last(self) -> None:
        s = summarize(
            node(
                reviewThreads={
                    "nodes": [
                        thread(bot("rabbit"), "2026-12-10T00:00:00Z"),
                        thread(user("me"), "2026-12-11T00:00:00Z"),
                        thread(user("rev"), "2026-12-09T00:00:00Z", resolved=True),
                    ]
                }
            ),
            NOW,
        )
        self.assertEqual(s["open_threads"], 1)

    def test_a_reply_not_submitted_yet_is_not_the_last_word(self) -> None:
        def said(login: str, state: str) -> Raw:
            return {"author": user(login), "createdAt": "2026-12-10T00:00:00Z", "state": state}

        asked, draft = said("rev", "SUBMITTED"), said("me", "PENDING")
        for comments, still_open in (
            ([asked, draft], 1),
            ([asked, draft, draft], 1),
            ([asked, said("me", "SUBMITTED"), draft], 0),
            ([said("me", "SUBMITTED"), said("rev", "PENDING")], 0),
            ([said("rev", "PENDING")], 0),
        ):
            unresolved = {"isResolved": False, "comments": {"nodes": comments}}
            s = summarize(node(reviewThreads={"nodes": [unresolved]}), NOW)
            self.assertEqual(s["open_threads"], still_open)

    def test_the_state_of_the_last_comments_of_a_thread_is_asked_for(self) -> None:
        self.assertRegex(
            pr_status.first_query(),
            r"isResolved comments\(last: 10\) \{[^}]*\{[^}]*\} createdAt state",
        )


class ReviewBodies(unittest.TestCase):
    def test_bot_review_with_findings_after_my_last_word_is_unanswered(self) -> None:
        s = summarize(
            node(
                comments={"nodes": [comment(user("me"), "2026-12-09T00:00:00Z")]},
                reviews={
                    "nodes": [
                        review(
                            bot("rabbit"),
                            "COMMENTED",
                            "2026-12-10T00:00:00Z",
                            body="## Actionable comments\n1",
                        )
                    ]
                },
            ),
            NOW,
        )
        self.assertEqual(s["bot_findings"], 1)

    def test_a_human_review_that_quotes_a_finding_is_not_a_bot_finding(self) -> None:
        quoted = review(
            user("rev"), "COMMENTED", "2026-12-10T00:00:00Z", body="<!-- cr-comment:v1:1 -->"
        )
        s = summarize(node(reviews={"nodes": [quoted]}), NOW)
        self.assertEqual((s["bot_findings"], s["human_review_bodies"]), (0, 1))

    def test_an_architecture_row_counts_without_any_other_marker(self) -> None:
        body = "<!-- actionable-architecture-row:start -->\n<div>Retry storm.</div>"
        self.assertEqual(pr_status.body_findings(body), 1)

    def test_bot_review_items_that_link_their_own_thread_are_not_counted_twice(self) -> None:
        body = (
            "## Actionable comments\n<ol>\n"
            '<li><a href="https://github.com/o/r/pull/7#discussion_r1">Fix A</a></li>\n'
            '<li><a href="https://github.com/o/r/pull/7#discussion_r2">Fix B</a></li>\n</ol>'
        )
        s = summarize(
            node(
                reviews={
                    "nodes": [review(bot("rabbit"), "COMMENTED", "2026-12-10T00:00:00Z", body=body)]
                }
            ),
            NOW,
        )
        self.assertEqual(s["bot_findings"], 0)

    def test_bot_review_items_without_a_thread_are_counted(self) -> None:
        body = (
            "## Actionable comments\n<ol>\n"
            "<li><div><strong>Use documentation "
            "prefixes.</strong></div><div>fixtures.yaml</div></li>\n"
            '<li><a href="https://github.com/o/r/pull/7#discussion_r2">Fix B</a></li>\n</ol>'
        )
        s = summarize(
            node(
                reviews={
                    "nodes": [review(bot("rabbit"), "COMMENTED", "2026-12-10T00:00:00Z", body=body)]
                }
            ),
            NOW,
        )
        self.assertEqual(s["bot_findings"], 1)

    def test_current_layout_counts_one_marker_per_finding_without_a_thread(self) -> None:
        body = (
            "<!-- actionable-findings-layout:v1 -->\n## Review comments\n#### Inline Comments\n"
            "<ol>\n"
            "<li>Fix A.<!-- actionable-inline:a1 --></li>\n"
            "<li>Fix B.<!-- actionable-inline:b2 --></li>\n</ol>\n"
            "<summary>Additional comments (2)</summary>\n<ul>\n"
            "<li><strong>Guard the cache.</strong><ul><li>first</li><li>second</li></ul>"
            "<!-- cr-comment:v1:03ad --></li>\n</ul>\n"
            "> **Pin the image.** registry.yaml<!-- cr-comment:v1:5bbc -->\n"
        )
        self.assertEqual(pr_status.body_findings(body), 2)

    def test_current_layout_without_markers_has_nothing_outside_threads(self) -> None:
        body = (
            "<!-- actionable-findings-layout:v1 -->\n#### Inline Comments\n<ol>\n"
            "<li>Fix A.<ul><li>detail</li></ul><!-- actionable-inline:a1 --></li>\n</ol>\n"
            '<img alt="Nitpick" src="badge.svg">'
        )
        self.assertEqual(pr_status.body_findings(body), 0)

    def test_architecture_rows_are_findings_without_a_thread(self) -> None:
        body = (
            "<!-- actionable-findings-layout:v1 -->\n#### Architecture Findings\n"
            "<!-- actionable-architecture-row:start -->\n<!-- severity:minor -->\n"
            "<div>Rollout loses Python-version alignment.</div>\n"
            "<!-- actionable-architecture-row:end -->\n"
            "<!-- actionable-architecture-row:start -->\n<!-- severity:minor -->\n"
            "<div>Rollout loses Python-version alignment.</div>\n"
            "<!-- actionable-architecture-row:end -->\n"
        )
        self.assertEqual(pr_status.body_findings(body), 2)

    def test_an_architecture_row_also_flagged_inline_already_has_a_thread(self) -> None:
        row = (
            "<!-- actionable-architecture-row:start -->\n<div>{}</div>\n"
            "<!-- actionable-architecture-row:end -->\n\n{}</dd>\n"
        )
        body = (
            "<!-- actionable-findings-layout:v1 -->\n#### Architecture Findings\n<dl>"
            + row.format("Shared writer leaks access.", "<em>Also flagged inline.</em>\n\n")
            + row.format("Windows ACL missing.", "<em>Also flagged inline.</em>\n\n")
            + row.format("Rollout loses version alignment.", "")
            + row.format("Retry storm on restart.", "")
            + "</dl>"
        )
        self.assertEqual(pr_status.body_findings(body), 2)
        later = (
            "<summary>Duplicate comments</summary>"
            "<div>Also flagged inline in an earlier review.</div>"
        )
        self.assertEqual(pr_status.body_findings(body + later), 2)

    def test_the_inline_flag_without_a_definition_list_is_read_right_after_the_row(self) -> None:
        row = (
            "<!-- actionable-architecture-row:start -->\n\n<sub>Major</sub> {}\n\n"
            "<!-- actionable-architecture-row:end -->\n\n{}"
        )
        body = (
            "<!-- actionable-findings-layout:v1 -->\n#### Architecture Findings\n"
            + row.format("Queue head is dropped on failure.", "_Also flagged inline._\n\n")
            + row.format("Retries ignore the backoff.", "---\n\n")
            + "<details><summary>Prompt for all review comments with AI agents</summary>\n"
            "Architecture: retries ignore the backoff. Also flagged inline: queue head.\n"
            "</dd></details>"
        )
        self.assertEqual(pr_status.body_findings(body), 1)

    def test_every_counted_container_adds_up(self) -> None:
        body = (
            "<!-- actionable-findings-layout:v1 -->\n#### Inline Comments\n<ol>\n"
            "<li>Fix A.<!-- actionable-inline:a1 --></li>\n</ol>\n#### Architecture Findings\n"
            "<!-- actionable-architecture-row:start -->\n<!-- severity:minor -->\n"
            "<div>Rollout loses Python-version alignment.</div>\n"
            "<!-- actionable-architecture-row:end -->\n"
            "<!-- actionable-architecture-row:start -->\n<!-- severity:minor -->\n"
            "<div>Rollout loses Python-version alignment.</div>\n"
            "<!-- actionable-architecture-row:end -->\n"
            "<summary>Nitpick comments (3)</summary>\n"
            "<li>One.<!-- cr-comment:v1:01 --></li><li>Two.<!-- cr-comment:v1:02 --></li>"
            "<li>Three.<!-- cr-comment:v1:03 --></li>"
        )
        self.assertEqual(pr_status.body_findings(body), 5)

    def test_follow_up_comments_are_counted_by_marker_without_list_items(self) -> None:
        body = (
            "## Follow-up Comments\n<details><summary>Suggested test assertion</summary>"
            "use assertEqual<!-- cr-comment:v1:75bd --></details>"
        )
        self.assertEqual(pr_status.body_findings(body), 1)

    def test_inline_comment_items_have_their_own_thread_and_are_not_counted(self) -> None:
        body = (
            "## Review comments\n#### Inline Comments\n<ol>\n"
            "<li>Document the re-export.<!-- actionable-inline:c03c --></li>\n"
            "<li>Add the golden.<!-- actionable-inline:2d6c --></li>\n</ol>\n"
            "<summary>Nitpick comments (1)</summary><ol>\n"
            "<li><div><strong>Extend coverage.</strong></div><div>app.zig</div></li>\n</ol>"
        )
        s = summarize(
            node(
                reviews={
                    "nodes": [review(bot("rabbit"), "COMMENTED", "2026-12-10T00:00:00Z", body=body)]
                }
            ),
            NOW,
        )
        self.assertEqual(s["bot_findings"], 1)

    def test_a_classic_header_counting_inline_comments_is_not_a_body_finding(self) -> None:
        body = (
            "<!-- coderabbit-ai-generated:v1 -->\n\n**Actionable comments posted: 1**\n\n---\n\n"
            "<details><summary>Prompt to fix all issues</summary><dl><dd>Inline comments: line "
            "184</dd></dl></details>"
        )
        self.assertEqual(pr_status.body_findings(body), 0)

    def test_a_classic_section_without_list_items_is_counted_by_its_header(self) -> None:
        body = (
            "**Actionable comments posted: 2**\n\n<details>\n"
            "<summary>Nitpick comments (3)</summary><blockquote>"
            "`12-15`: **Name it.**</blockquote></details>\n"
            "<details>\n<summary>Outside diff range comments (1)</summary><blockquote>`3`: "
            "**Pin.**</blockquote></details>"
        )
        self.assertEqual(pr_status.body_findings(body), 4)

    def test_additional_comments_before_the_v1_layout_are_confirmations_not_findings(self) -> None:
        body = (
            "<details>\n<summary>🔇 Additional comments (2)</summary><blockquote>\n"
            "<details>\n<summary>src/embed.rs (2)</summary><blockquote>\n"
            "`10-12`: **LGTM!**<!-- cr-comment:v1:aa01 -->\n"
            "`20-24`: **LGTM!**<!-- cr-comment:v1:aa02 -->\n"
            "</blockquote></details>\n</blockquote></details>\n"
            "<details>\n<summary>🧹 Nitpick comments (1)</summary><blockquote>\n"
            "`3`: **Name the constant.**<!-- cr-comment:v1:bb01 -->\n</blockquote></details>"
        )
        self.assertEqual(pr_status.body_findings(body), 1)

    def test_additional_comments_in_the_v1_layout_are_findings(self) -> None:
        body = (
            "<!-- actionable-findings-layout:v1 -->\n<details>\n"
            "<summary>Additional comments (2)</summary><blockquote>\n"
            "`10`: **Guard it.**<!-- cr-comment:v1:aa01 -->\n"
            "`20`: **Pin it.**<!-- cr-comment:v1:aa02 -->\n"
            "</blockquote></details>"
        )
        self.assertEqual(pr_status.body_findings(body), 2)

    def test_only_the_classic_heading_is_skipped(self) -> None:
        item = (
            "<blockquote>\n`1-3`: **Preserve nonempty whitespace-only pages.**<!-- "
            "cr-comment:v1:cc01 -->\n"
            "</blockquote></details>"
        )
        icon = '<picture><img src="info.svg" alt=""></picture>'
        for summary in (
            f"{icon} Additional comments: 1",
            f"{icon} Additional comments (1)",
            "Additional comments: 1",
            "Additional comments",
            "Duplicate comments: 1",
        ):
            body = f"<details>\n<summary>{summary}</summary>{item}"
            self.assertEqual(pr_status.body_findings(body), 1, summary)

    def test_a_matching_heading_inside_a_dropped_section_does_not_reopen_it(self) -> None:
        body = (
            "<details>\n<summary>🔇 Additional comments (3)</summary><blockquote>\n"
            "<details>\n<summary>♻️ Duplicate comments (1)</summary><blockquote>\n"
            "`1`: **LGTM!**<!-- cr-comment:v1:aa01 -->\n</blockquote></details>\n"
            "`5`: **LGTM!**<!-- cr-comment:v1:aa02 -->\n`9`: **LGTM!**<!-- cr-comment:v1:aa03 -->\n"
            "</blockquote></details>\n"
            "<details>\n<summary>🧹 Nitpick comments (1)</summary><blockquote>\n"
            "`3`: **Name it.**<!-- cr-comment:v1:bb01 -->\n</blockquote></details>"
        )
        self.assertEqual(pr_status.body_findings(body), 1)

    def test_a_dropped_section_that_never_closes_runs_to_the_end(self) -> None:
        finding = "<!-- cr-comment:v1:aa01 -->"
        for tail in ("", "<blockquote>\n`1`: **LGTM!**" + finding):
            body = f"{finding}<summary>Additional comments (1)</summary>{tail}"
            self.assertEqual(pr_status.body_findings(body), 1, tail)

    def test_a_duplicate_comments_section_repeats_earlier_comments(self) -> None:
        body = (
            "**Actionable comments posted: 0**\n\n<details>\n"
            "<summary>♻️ Duplicate comments (1)</summary><blockquote>\n"
            "`7-9`: _🧹 Nitpick_ **Still unpinned.**\n</blockquote></details>"
        )
        self.assertEqual(pr_status.body_findings(body), 0)

    def test_an_item_whose_thread_link_is_far_from_its_start_is_counted(self) -> None:
        body = (
            "## Actionable comments\n<ol>\n<li><div>"
            + "x" * 400
            + '<a href="https://github.com/o/r/pull/7#discussion_r1">see</a></div></li>\n</ol>'
        )
        self.assertEqual(pr_status.body_findings(body), 1)

    def test_my_review_is_my_last_word_too(self) -> None:
        s = summarize(
            node(
                reviews={
                    "nodes": [
                        review(
                            bot("rabbit"),
                            "COMMENTED",
                            "2026-12-10T00:00:00Z",
                            body="## Actionable comments\n1",
                        ),
                        review(user("me"), "COMMENTED", "2026-12-11T00:00:00Z", body="answered"),
                    ]
                }
            ),
            NOW,
        )
        self.assertEqual(s["bot_findings"], 0)

    def test_human_review_bodies_before_my_last_word_are_answered(self) -> None:
        s = summarize(
            node(
                comments={"nodes": [comment(user("me"), "2026-12-11T00:00:00Z")]},
                reviews={
                    "nodes": [
                        review(user("rev"), "COMMENTED", "2026-12-10T00:00:00Z", body="question")
                    ]
                },
            ),
            NOW,
        )
        self.assertEqual(s["human_review_bodies"], 0)

    def test_bot_review_before_my_last_word_is_answered(self) -> None:
        s = summarize(
            node(
                comments={"nodes": [comment(user("me"), "2026-12-11T00:00:00Z")]},
                reviews={
                    "nodes": [
                        review(
                            bot("rabbit"),
                            "COMMENTED",
                            "2026-12-10T00:00:00Z",
                            body="Outside diff range comments",
                        )
                    ]
                },
            ),
            NOW,
        )
        self.assertEqual(s["bot_findings"], 0)

    def test_standing_changes_request_is_listed_even_after_a_reply(self) -> None:
        s = summarize(
            node(
                comments={"nodes": [comment(user("me"), "2026-12-12T00:00:00Z")]},
                reviews={
                    "nodes": [review(user("rev"), "CHANGES_REQUESTED", "2026-12-10T00:00:00Z")]
                },
            ),
            NOW,
        )
        self.assertEqual(s["changes_requested"], ["rev"])

    def test_standing_change_requests_are_listed_in_alphabetical_order(self) -> None:
        nodes = [
            review(user(login), "CHANGES_REQUESTED", f"2026-12-10T0{i}:00:00Z")
            for i, login in enumerate(["c", "a", "b"])
        ]
        s = summarize(node(reviews={"nodes": nodes}), NOW)
        self.assertEqual(s["changes_requested"], ["a", "b", "c"])

    def test_review_bodies_count_only_plain_comment_reviews(self) -> None:
        s = summarize(
            node(
                reviews={
                    "nodes": [
                        review(user("rev"), "COMMENTED", "2026-12-10T00:00:00Z", body="question"),
                        review(user("rev"), "COMMENTED", "2026-12-10T01:00:00Z", body="  "),
                        review(user("lead"), "APPROVED", "2026-12-10T02:00:00Z", body="ship it"),
                    ]
                }
            ),
            NOW,
        )
        self.assertEqual(s["human_review_bodies"], 1)

    def test_changes_request_superseded_by_approval_is_not_listed(self) -> None:
        s = summarize(
            node(
                reviews={
                    "nodes": [
                        review(user("rev"), "CHANGES_REQUESTED", "2026-12-10T00:00:00Z"),
                        review(user("rev"), "APPROVED", "2026-12-11T00:00:00Z"),
                    ]
                }
            ),
            NOW,
        )
        self.assertEqual(s["changes_requested"], [])


class Overflow(unittest.TestCase):
    OVERFLOW = (
        "<!-- coderabbit-collapsed-overflow:v1:ab9eaf12:1 -->\n"
        "Review comments that did not fit the review summary (part 1/1)\n"
        "<!-- cr-comment:v1:01 --> One.\n<!-- cr-comment:v1:02 --> Two.\n"
    )

    def test_findings_in_an_overflow_comment_after_my_last_word_are_unanswered(self) -> None:
        s = summarize(
            node(
                comments={
                    "nodes": [
                        comment(user("me"), "2026-12-09T00:00:00Z"),
                        comment(bot("coderabbitai"), "2026-12-10T00:00:00Z", body=self.OVERFLOW),
                    ]
                }
            ),
            NOW,
        )
        self.assertEqual(s["bot_findings"], 2)

    def test_an_overflow_comment_before_my_last_word_is_answered(self) -> None:
        s = summarize(
            node(
                comments={
                    "nodes": [
                        comment(bot("coderabbitai"), "2026-12-10T00:00:00Z", body=self.OVERFLOW),
                        comment(user("me"), "2026-12-11T00:00:00Z"),
                    ]
                }
            ),
            NOW,
        )
        self.assertEqual(s["bot_findings"], 0)

    def test_a_human_quoting_an_overflow_comment_adds_no_findings(self) -> None:
        s = summarize(
            node(
                comments={
                    "nodes": [
                        comment(user("rev"), "2026-12-10T00:00:00Z", body="> " + self.OVERFLOW)
                    ]
                }
            ),
            NOW,
        )
        self.assertEqual(s["bot_findings"], 0)

    def test_other_bot_comments_carry_no_findings(self) -> None:
        s = summarize(
            node(
                comments={
                    "nodes": [
                        comment(
                            bot("coderabbitai"),
                            "2026-12-10T00:00:00Z",
                            body="Walkthrough <!-- cr-comment:v1:01 -->",
                        )
                    ]
                }
            ),
            NOW,
        )
        self.assertEqual(s["bot_findings"], 0)


class Comments(unittest.TestCase):
    def test_human_comments_before_my_last_word_are_answered(self) -> None:
        s = summarize(
            node(
                comments={
                    "nodes": [
                        comment(user("rev"), "2026-12-09T00:00:00Z"),
                        comment(user("me"), "2026-12-10T00:00:00Z"),
                    ]
                }
            ),
            NOW,
        )
        self.assertEqual(s["open_comments"], 0)

    def test_what_came_in_the_second_of_my_last_word_is_answered(self) -> None:
        at, finding = "2026-12-10T00:00:00Z", "<!-- cr-comment:v1:1 -->"
        s = summarize(
            node(
                comments={
                    "nodes": [
                        comment(user("me"), at),
                        comment(user("rev"), at),
                        comment(bot("rabbit"), at, pr_status.CODERABBIT_OVERFLOW + finding),
                    ]
                },
                reviews={
                    "nodes": [
                        review(user("rev"), "COMMENTED", at, body="why?"),
                        review(bot("rabbit"), "COMMENTED", at, body=finding),
                    ]
                },
            ),
            NOW,
        )
        self.assertEqual(pr_status.cell_unanswered(s), "\N{EM DASH}")

    def test_only_the_pause_notice_and_the_resume_command_change_the_pause(self) -> None:
        first, second = "2026-12-10T00:00:00Z", "2026-12-11T00:00:00Z"
        said = comment(bot("rabbit"), first, "a walkthrough")
        self.assertFalse(summarize(node(comments={"nodes": [said]}), NOW)["bot_paused"])
        notice = comment(bot("rabbit"), first, "CodeRabbit paused automatic reviews")
        reply = comment(user("rev"), second, "looks good")
        s = summarize(node(comments={"nodes": [notice, reply]}), NOW)
        self.assertTrue(s["bot_paused"])

    def test_the_latest_of_my_comments_is_my_last_word(self) -> None:
        nodes = [
            comment(user("me"), "2026-12-08T00:00:00Z"),
            comment(user("rev"), "2026-12-09T00:00:00Z"),
            comment(user("me"), "2026-12-10T00:00:00Z"),
        ]
        s = summarize(node(comments={"nodes": nodes}), NOW)
        self.assertEqual(s["open_comments"], 0)

    def test_human_comment_after_my_last_word_is_unanswered_bot_comment_is_not(self) -> None:
        s = summarize(
            node(
                comments={
                    "nodes": [
                        comment(user("me"), "2026-12-09T00:00:00Z"),
                        comment(user("rev"), "2026-12-10T00:00:00Z"),
                        comment(bot("rabbit"), "2026-12-10T00:00:00Z"),
                    ]
                }
            ),
            NOW,
        )
        self.assertEqual(s["open_comments"], 1)

    PAUSED = (
        "@me CodeRabbit paused automatic reviews for this PR after reaching the reviewed commit "
        "limit. "
        "Later commits may go unreviewed while reviews are paused. "
        "Comment `@coderabbitai resume` to resume automatic reviews."
    )

    def test_paused_bot_reviews_are_noted(self) -> None:
        s = summarize(
            node(
                comments={
                    "nodes": [
                        comment(bot("coderabbitai"), "2026-12-10T00:00:00Z", body=self.PAUSED)
                    ]
                }
            ),
            NOW,
        )
        self.assertTrue(s["bot_paused"])

    def test_a_later_resume_command_clears_the_pause(self) -> None:
        s = summarize(
            node(
                comments={
                    "nodes": [
                        comment(bot("coderabbitai"), "2026-12-10T00:00:00Z", body=self.PAUSED),
                        comment(user("me"), "2026-12-11T00:00:00Z", body="@CodeRabbitAI resume"),
                    ]
                }
            ),
            NOW,
        )
        self.assertFalse(s["bot_paused"])

    def test_a_login_with_the_bot_suffix_is_a_bot_whatever_its_type(self) -> None:
        said = comment(user("ci[bot]"), "2026-12-10T00:00:00Z")
        self.assertEqual(summarize(node(comments={"nodes": [said]}), NOW)["open_comments"], 0)

    def test_only_the_bot_pauses_reviews(self) -> None:
        self.assertFalse(summarize(node(), NOW)["bot_paused"])
        s = summarize(
            node(
                comments={
                    "nodes": [
                        comment(
                            user("rev"),
                            "2026-12-10T00:00:00Z",
                            body="> " + self.PAUSED.split(". ")[0],
                        )
                    ]
                }
            ),
            NOW,
        )
        self.assertFalse(s["bot_paused"])

    def test_a_pause_after_the_last_resume_still_counts(self) -> None:
        s = summarize(
            node(
                comments={
                    "nodes": [
                        comment(user("me"), "2026-12-09T00:00:00Z", body="@coderabbitai resume"),
                        comment(bot("coderabbitai"), "2026-12-10T00:00:00Z", body=self.PAUSED),
                    ]
                }
            ),
            NOW,
        )
        self.assertTrue(s["bot_paused"])


class Waiting(unittest.TestCase):
    def test_waiting_counts_from_the_last_human_review(self) -> None:
        s = summarize(
            node(
                reviews={
                    "nodes": [
                        review(bot("rabbit"), "COMMENTED", "2026-12-14T00:00:00Z"),
                        review(user("rev"), "COMMENTED", "2026-12-10T00:00:00Z", body="hi"),
                    ]
                }
            ),
            NOW,
        )
        self.assertEqual((s["waiting_days"], s["waiting_since"]), (5, "review"))

    def test_my_own_review_does_not_end_the_wait(self) -> None:
        s = summarize(
            node(
                reviews={
                    "nodes": [review(user("me"), "COMMENTED", "2026-12-14T00:00:00Z", body="x")]
                }
            ),
            NOW,
        )
        self.assertEqual((s["waiting_days"], s["waiting_since"]), (14, "opened"))

    def test_without_a_human_review_waiting_counts_from_the_opening(self) -> None:
        s = summarize(node(), NOW)
        self.assertEqual((s["waiting_days"], s["waiting_since"]), (14, "opened"))


class Approval(unittest.TestCase):
    def test_approval_on_an_older_commit_is_stale(self) -> None:
        s = summarize(
            node(
                reviewDecision="APPROVED",
                reviews={
                    "nodes": [
                        review(user("rev"), "APPROVED", "2026-12-10T00:00:00Z", commit="b" * 40)
                    ]
                },
            ),
            NOW,
        )
        self.assertEqual(s["approval"], "stale")

    def test_an_approval_withdrawn_by_a_later_change_request_does_not_count(self) -> None:
        s = summarize(
            node(
                reviewDecision="CHANGES_REQUESTED",
                reviews={
                    "nodes": [
                        review(user("old"), "APPROVED", "2026-12-09T00:00:00Z", commit="b" * 40),
                        review(user("rev"), "APPROVED", "2026-12-10T00:00:00Z"),
                        review(user("rev"), "CHANGES_REQUESTED", "2026-12-11T00:00:00Z"),
                    ]
                },
            ),
            NOW,
        )
        self.assertEqual(s["approval"], "stale")

    def test_a_dismissed_approval_is_no_approval(self) -> None:
        s = summarize(
            node(reviews={"nodes": [review(user("rev"), "DISMISSED", "2026-12-10T00:00:00Z")]}), NOW
        )
        self.assertIsNone(s["approval"])

    def test_a_decision_carried_by_a_bot_approval_is_not_called_stale(self) -> None:
        s = summarize(
            node(
                reviewDecision="APPROVED",
                reviews={
                    "nodes": [review(bot("github-actions"), "APPROVED", "2026-12-10T00:00:00Z")]
                },
            ),
            NOW,
        )
        self.assertIsNone(s["approval"])

    def test_approval_on_the_head_is_current(self) -> None:
        s = summarize(
            node(
                reviewDecision="APPROVED",
                reviews={"nodes": [review(user("rev"), "APPROVED", "2026-12-10T00:00:00Z")]},
            ),
            NOW,
        )
        self.assertEqual(s["approval"], "head")


class Conflict(unittest.TestCase):
    def test_conflicting_or_dirty_is_a_conflict(self) -> None:
        self.assertTrue(summarize(node(mergeable="CONFLICTING"), NOW)["conflict"])
        self.assertTrue(summarize(node(mergeStateStatus="DIRTY"), NOW)["conflict"])
        self.assertFalse(summarize(node(), NOW)["conflict"])

    def test_unknown_mergeability_is_reported_as_unknown(self) -> None:
        self.assertIsNone(
            summarize(node(mergeable="UNKNOWN", mergeStateStatus="UNKNOWN"), NOW)["conflict"]
        )


class Ci(unittest.TestCase):
    def test_an_expected_status_is_pending(self) -> None:
        s = summarize(node(commits=checks(status("required", "EXPECTED"))), NOW)
        self.assertEqual(pr_status.cell_ci(s), "🟡 pending 1")

    def test_a_rerun_replaces_the_failed_attempt_of_the_same_check(self) -> None:
        s = summarize(
            node(
                commits=checks(
                    run("e2e", "FAILURE", started="2026-12-10T00:00:00Z"),
                    run("e2e", None, status="IN_PROGRESS", started="2026-12-11T00:00:00Z"),
                    run("lint", "SUCCESS"),
                )
            ),
            NOW,
        )
        self.assertEqual((s["ci_failing"], s["ci_pending"]), ([], ["e2e"]))

    def test_of_two_runs_started_together_the_one_listed_last_counts(self) -> None:
        s = summarize(node(commits=checks(run("e2e", "FAILURE"), run("e2e", "SUCCESS"))), NOW)
        self.assertEqual(s["ci_failing"], [])

    def test_an_older_run_listed_after_a_newer_one_does_not_replace_it(self) -> None:
        contexts = checks(
            run("e2e", "SUCCESS", started="2026-12-11T00:00:00Z"),
            run("e2e", "FAILURE", started="2026-12-10T00:00:00Z"),
        )
        s = summarize(node(commits=contexts), NOW)
        self.assertEqual(pr_status.cell_ci(s), "🟢")

    def test_the_same_check_name_from_another_event_or_workflow_is_a_separate_check(self) -> None:
        s = summarize(
            node(
                commits=checks(
                    run("build", "FAILURE", started="2026-12-08T00:00:00Z"),
                    run(
                        "build",
                        "SKIPPED",
                        started="2026-12-09T00:00:00Z",
                        event="pull_request_review",
                    ),
                    run("build", "SUCCESS", started="2026-12-09T00:00:00Z", workflow="release"),
                    status("build", "PENDING", created="2026-12-11T00:00:00Z"),
                )
            ),
            NOW,
        )
        self.assertEqual(
            (s["ci_failing"], s["ci_pending"], s["ci_total"]), (["build"], ["build"], 4)
        )

    def test_check_names_are_listed_in_alphabetical_order(self) -> None:
        names = ["d", "a", "e", "c", "b"]
        failing = summarize(node(commits=checks(*(run(n, "ERROR") for n in names))), NOW)
        waiting = summarize(node(commits=checks(*(status(n, "PENDING") for n in names))), NOW)
        self.assertEqual(failing["ci_failing"], sorted(names))
        self.assertEqual(waiting["ci_pending"], sorted(names))

    def test_a_name_failing_in_two_workflows_is_listed_once(self) -> None:
        s = summarize(
            node(
                commits=checks(run("build", "FAILURE"), run("build", "FAILURE", workflow="release"))
            ),
            NOW,
        )
        self.assertEqual(s["ci_failing"], ["build"])

    def test_a_check_run_outside_actions_is_keyed_by_its_name_apart_from_commit_statuses(
        self,
    ) -> None:
        external: Raw = {
            "__typename": "CheckRun",
            "name": "DCO",
            "conclusion": "FAILURE",
            "status": "COMPLETED",
            "startedAt": "2026-12-10T00:00:00Z",
            "checkSuite": {"workflowRun": None},
        }
        s = summarize(
            node(
                commits=checks(external, status("DCO", "SUCCESS", created="2026-12-11T00:00:00Z"))
            ),
            NOW,
        )
        self.assertEqual(s["ci_failing"], ["DCO"])

    def test_failed_status_context_counts_as_failing(self) -> None:
        s = summarize(node(commits=checks(status("DCO", "FAILURE"))), NOW)
        self.assertEqual(s["ci_failing"], ["DCO"])

    def test_timeouts_and_errors_count_as_failing(self) -> None:
        s = summarize(node(commits=checks(run("e2e", "TIMED_OUT"), status("gate", "ERROR"))), NOW)
        self.assertEqual(s["ci_failing"], ["e2e", "gate"])

    def test_a_cancelled_or_stale_newest_run_is_not_green(self) -> None:
        for conclusion in ("CANCELLED", "STALE"):
            s = summarize(node(commits=checks(run("e2e", conclusion), run("lint", "NEUTRAL"))), NOW)
            self.assertEqual(pr_status.cell_ci(s), "🔴 e2e", conclusion)

    def test_neutral_and_skipped_checks_pass(self) -> None:
        s = summarize(node(commits=checks(run("a", "SKIPPED"), run("b", "NEUTRAL"))), NOW)
        self.assertEqual((s["ci_failing"], s["ci_pending"], s["ci_total"]), ([], [], 2))
        self.assertEqual(pr_status.cell_ci(s), "🟢")

    def test_a_check_that_could_not_start_or_needs_action_did_not_pass(self) -> None:
        s = summarize(
            node(commits=checks(run("a", "STARTUP_FAILURE"), run("b", "ACTION_REQUIRED"))), NOW
        )
        self.assertEqual(pr_status.cell_ci(s), "🔴 a, b")

    def test_a_check_that_is_not_completed_is_pending_whatever_it_concluded(self) -> None:
        s = summarize(node(commits=checks(run("e2e", "FAILURE", status="IN_PROGRESS"))), NOW)
        self.assertEqual((s["ci_failing"], s["ci_pending"]), ([], ["e2e"]))

    def test_a_completed_check_without_a_conclusion_is_pending(self) -> None:
        s = summarize(node(commits=checks(run("e2e", None))), NOW)
        self.assertEqual((s["ci_failing"], s["ci_pending"]), ([], ["e2e"]))

    def test_a_run_that_has_not_started_is_older_than_one_that_has(self) -> None:
        waiting = {**run("e2e", None, status="QUEUED"), "startedAt": None}
        for contexts in ([waiting, run("e2e", "SUCCESS")], [run("e2e", "SUCCESS"), waiting]):
            s = summarize(node(commits=checks(*contexts)), NOW)
            self.assertEqual((s["ci_pending"], s["ci_total"]), ([], 1))

    def test_a_pr_without_checks_shows_a_dash(self) -> None:
        self.assertEqual(pr_status.cell_ci(summarize(node(), NOW)), "\N{EM DASH}")


class State(unittest.TestCase):
    def test_a_pr_that_is_no_longer_open_says_so(self) -> None:
        s = summarize(node(state="MERGED", mergeable="UNKNOWN", mergeStateStatus="UNKNOWN"), NOW)
        self.assertEqual(pr_status.cell_notes(s).split("; ")[0], "merged")
        self.assertNotIn("unknown", pr_status.render([("o/r", s)]))


class Render(unittest.TestCase):
    def test_the_unanswered_cell_names_each_kind_of_item(self) -> None:
        s = summarize(
            node(
                reviews={
                    "nodes": [
                        review(
                            bot("rabbit"),
                            "COMMENTED",
                            "2026-12-10T00:00:00Z",
                            body="<!-- cr-comment:v1:1 --><!-- cr-comment:v1:2 -->",
                        ),
                        review(
                            user("rev"), "CHANGES_REQUESTED", "2026-12-10T00:00:00Z", body="fix"
                        ),
                    ]
                }
            ),
            NOW,
        )
        self.assertEqual(
            pr_status.cell_unanswered(s), "changes requested: rev; bot findings outside threads: 2"
        )

    def test_the_unanswered_cell_counts_threads_and_human_words(self) -> None:
        s = summarize(
            node(
                reviewThreads={"nodes": [thread(user("rev"), "2026-12-10T00:00:00Z")]},
                reviews={
                    "nodes": [review(user("rev"), "COMMENTED", "2026-12-10T00:00:00Z", body="why?")]
                },
                comments={"nodes": [comment(user("rev"), "2026-12-10T00:00:00Z")] * 2},
            ),
            NOW,
        )
        self.assertEqual(
            pr_status.cell_unanswered(s), "threads: 1; review comments: 1; comments: 2"
        )

    def test_the_conflict_cell_is_filled_only_for_an_open_pr(self) -> None:
        for mergeable, state, cell in (
            ("CONFLICTING", "OPEN", "yes"),
            ("MERGEABLE", "OPEN", "no"),
            ("UNKNOWN", "OPEN", "unknown"),
            ("CONFLICTING", "CLOSED", "\N{EM DASH}"),
        ):
            s = summarize(node(mergeable=mergeable, state=state), NOW)
            header, _, row = pr_status.render([("o/r", s)]).splitlines()
            column = header.split(" | ").index("Conflict")
            self.assertEqual(row.split(" | ")[column], cell)

    def test_a_requested_team_is_shown_by_its_slug(self) -> None:
        team = {"requestedReviewer": {"__typename": "Team", "slug": "core"}}
        self.assertEqual(
            summarize(node(reviewRequests={"nodes": [team]}), NOW)["requested"], ["core"]
        )

    def test_every_cell_is_escaped_so_a_row_keeps_its_cell_count(self) -> None:
        for base in (head_of(), head_of(3)):
            s = summarize(
                node(
                    baseRefName="feat|x",
                    baseRef=base,
                    commits=checks(run("build | linux", "FAILURE")),
                ),
                NOW,
            )
            header, _, row = pr_status.render([("o/r", s)]).splitlines()
            self.assertEqual(len(re.findall(r"(?<!\\)\|", row)), header.count("|"))

    def test_a_reviewer_without_a_login_or_slug_is_shown_by_type(self) -> None:
        s = summarize(
            node(
                reviewRequests={
                    "nodes": [
                        {"requestedReviewer": {"__typename": "EnterpriseTeam"}},
                        {"requestedReviewer": None},
                        {"requestedReviewer": {"__typename": "User", "login": "rev"}},
                    ]
                }
            ),
            NOW,
        )
        self.assertEqual(s["requested"], ["EnterpriseTeam", "rev"])

    def test_pipes_are_escaped_and_long_reviewer_lists_are_cut(self) -> None:
        s = summarize(
            node(
                title="a | b",
                reviewRequests={
                    "nodes": [{"requestedReviewer": {"login": n}} for n in ("d", "c", "b", "a")]
                },
            ),
            NOW,
        )
        table = pr_status.render([("o/r", s), ("o/r", {"number": 9, "error": "x | y"})])
        self.assertIn("a \\| b", table)
        self.assertIn("requested: a, b, c +1", table)
        self.assertIn("error: x \\| y", table)


class FakeCli:
    """Answers the gh subcommands the script runs; a PR missing from `prs` is a plain open one."""

    def __init__(
        self,
        prs: Mapping[tuple[str, int], Raw] | None = None,
        listed: Sequence[tuple[str, int, bool]] = (),
        searched: Sequence[tuple[str, int, bool]] = (),
        current: str | None = None,
        broken: Collection[tuple[str, int]] = (),
        missing: Collection[str] = (),
        teams: Mapping[str, list[str]] | None = None,
        incomplete: Collection[int] = (),
        rate_limited: int = 0,
    ) -> None:
        """`listed` answers a search in repo:, `searched` one in user:.

        Their items are (repository, number, draft).
        """
        self.prs, self.listed, self.searched, self.teams = prs or {}, listed, searched, teams or {}
        self.current, self.broken, self.missing = current, broken, missing
        self.incomplete, self.rate_limited = incomplete, rate_limited
        self.calls: list[tuple[str, ...]] = []
        self.searches: list[dict[str, str]] = []

    def fetched(self) -> list[str]:
        reads = (
            dict(p.split("=", 1) for p in args[3::2])
            for args in self.calls
            if args[:2] == ("api", "graphql")
        )
        return [f"{v['owner']}/{v['name']}#{v['number']}" for v in reads]

    def __call__(self, *args: str) -> str:
        self.calls.append(args)
        if args[:4] == ("api", "--method", "GET", "search/issues"):
            fields = dict(p.split("=", 1) for p in args[5::2])
            self.searches.append(fields)
            if self.rate_limited:
                self.rate_limited -= 1
                raise RuntimeError("gh: API rate limit exceeded for user ID 1. (HTTP 403)")
            scope = re.search(r"(repo|user):(\S+) is:pr is:open( draft:false)?$", fields["q"])
            assert scope is not None
            kind, name, no_drafts = scope.groups()
            if kind == "repo" and name in self.missing:
                raise RuntimeError(
                    "gh: Validation Failed (HTTP 422): "
                    "The listed users and repositories cannot be searched"
                )
            hits = [
                (r, n, d)
                for r, n, d in (self.listed if kind == "repo" else self.searched)
                if (r if kind == "repo" else r.split("/")[0]).lower() == name.lower()
                and not (d and no_drafts)
            ]
            size, page = int(fields["per_page"]), int(fields["page"])
            return json.dumps(
                {
                    "total_count": len(hits),
                    "incomplete_results": page in self.incomplete,
                    "items": [
                        {
                            "number": n,
                            "draft": d,
                            "repository_url": f"https://api.github.com/repos/{r}",
                        }
                        for r, n, d in hits[(page - 1) * size : page * size]
                    ],
                }
            )
        if args[:2] == ("api", "--paginate"):
            team = args[2]
            if team not in self.teams:
                raise RuntimeError("gh: Not Found (HTTP 404)")
            return "".join(f"{login}\n" for login in self.teams[team])
        if args[:2] == ("repo", "view"):
            if args[2] in self.missing:
                raise RuntimeError(
                    f"GraphQL: Could not resolve to a Repository with the name '{args[2]}'."
                )
            return json.dumps({"nameWithOwner": self.current if args[2] == "--json" else args[2]})
        v = dict(p.split("=", 1) for p in args[3::2])
        key = (f"{v['owner']}/{v['name']}", int(v["number"]))
        if key in self.broken:
            raise RuntimeError("gh: Could not resolve to a PullRequest")
        pr = self.prs.get(key) or node(number=key[1])
        return json.dumps({"data": {"repository": {"pullRequest": pr}}})


class Authors(unittest.TestCase):
    def test_everything_about_the_author_is_measured_against_each_prs_own_author(self) -> None:
        s = summarize(
            node(
                author=user("alice"),
                reviews={
                    "nodes": [
                        review(user("alice"), "COMMENTED", "2026-12-09T00:00:00Z", body="mine"),
                        review(user("me"), "COMMENTED", "2026-12-11T00:00:00Z"),
                    ]
                },
                comments={
                    "nodes": [
                        comment(user("me"), "2026-12-10T00:00:00Z"),
                        comment(user("alice"), "2026-12-12T00:00:00Z"),
                        comment(user("me"), "2026-12-13T00:00:00Z"),
                    ]
                },
                reviewThreads={
                    "nodes": [
                        thread(user("alice"), "2026-12-12T00:00:00Z"),
                        thread(user("me"), "2026-12-13T00:00:00Z"),
                    ]
                },
            ),
            NOW,
        )
        self.assertEqual(
            (s["author"], s["review"], s["open_comments"], s["open_threads"], s["waiting_since"]),
            ("alice", "comment", 1, 1, "review"),
        )

    def test_the_author_column_appears_only_when_rows_have_different_authors(self) -> None:
        one: list[tuple[str, Summary | ErrorRow]] = [
            ("o/r", summarize(node(number=n), NOW)) for n in (1, 2)
        ]
        self.assertNotIn("Author", pr_status.render(one))
        other = summarize(node(number=3, author=bot("renovate")), NOW)
        two = [*one, ("o/r", other), ("o/r", ErrorRow(number=4, error="x"))]
        lines = pr_status.render(two).splitlines()
        self.assertEqual(
            lines[0], "| PR | Title | Author | Waiting | Rev | CI | Conflict | Unanswered | Notes |"
        )
        self.assertIn("| me |", lines[2])
        self.assertIn("| renovate |", lines[4])
        self.assertEqual({line.count(" | ") for line in lines}, {8})


class Main(unittest.TestCase):
    def run_main(self, fake: FakeCli, *argv: str) -> tuple[int, str]:
        with (
            mock.patch.object(pr_status, "gh", fake),
            mock.patch.object(time, "sleep"),
            mock.patch.object(sys, "argv", ["pr_status.py", *argv]),
            mock.patch.object(sys, "stdout", io.StringIO()) as out,
        ):
            code = pr_status.main()
        return code, out.getvalue()

    def queries(
        self, *argv: str, teams: Mapping[str, list[str]] | None = None
    ) -> tuple[str, str, FakeCli]:
        """The query part of the search each scan sent, "" for none: repo: first, then user:."""
        fake = FakeCli(listed=[("o/r", 1, False)], searched=[("org/x", 2, False)], teams=teams)
        self.run_main(fake, "--repo", "o/r", "--org", "org", *argv)
        found = []
        for scope in ("repo:o/r", "user:org"):
            tail = f"{scope} is:pr is:open draft:false"
            found.append(
                next(f["q"] for f in fake.searches if f["q"].endswith(tail))[: -len(tail)].strip()
            )
        return found[0], found[1], fake

    def test_org_scan_skips_drafts(self) -> None:
        fake = FakeCli(searched=[("org/x", 1, False), ("org/x", 2, True)])
        self.run_main(fake, "--org", "org")
        self.assertEqual(fake.fetched(), ["org/x#1"])

    def test_without_an_author_or_a_search_the_scan_lists_my_prs(self) -> None:
        self.assertEqual(self.queries()[:2], ("author:@me", "author:@me"))

    def test_only_a_query_with_operators_or_parentheses_is_grouped(self) -> None:
        self.assertEqual(
            self.queries("--search", "author:a OR author:b")[:2], ("( author:a OR author:b )",) * 2
        )
        self.assertEqual(self.queries("--search", "(label:a)")[:2], ("( (label:a) )",) * 2)
        for search in ("label:a AND fix", "NOT label:b fix"):
            self.assertEqual(self.queries("--search", search)[:2], (f"( {search} )",) * 2)
        self.assertEqual(
            self.queries("--search", "-label:wip ORACLE")[:2], ("-label:wip ORACLE",) * 2
        )
        self.assertEqual(
            self.queries("--author", "a", "--search", "label:x")[:2], ("label:x author:a",) * 2
        )

    def test_an_author_is_a_search_for_that_author(self) -> None:
        self.assertEqual(
            self.queries("--author", "someone")[:2], ("author:someone", "author:someone")
        )

    def test_a_search_replaces_the_default_author(self) -> None:
        self.assertEqual(
            self.queries("--search", "-author:bot label:x")[:2], ("-author:bot label:x",) * 2
        )

    def test_an_empty_search_lists_every_author(self) -> None:
        for search in ("", "  "):
            repo, org, fake = self.queries("--search", search)
            self.assertEqual((repo, org), ("", ""))
            self.assertEqual(fake.fetched(), ["o/r#1", "org/x#2"])
        self.assertEqual(self.queries("--search", " ", "--author", "a")[:2], ("author:a",) * 2)

    def test_an_author_and_a_search_add_up_with_the_search_grouped(self) -> None:
        self.assertEqual(
            self.queries("--author", "a", "--search", "author:x OR label:bug")[:2],
            ("( ( author:x OR label:bug ) author:a )",) * 2,
        )

    def test_both_scans_send_the_search_word_for_word(self) -> None:
        search = '(label:a OR label:"x y") "fix: crash" won\'t'
        self.assertEqual(self.queries("--search", search)[:2], (f"( {search} )",) * 2)

    def test_every_search_sorts_the_newest_first_with_advanced_syntax(self) -> None:
        fake = self.queries()[2]
        self.assertEqual(
            {(f["sort"], f["advanced_search"]) for f in fake.searches}, {("created", "true")}
        )
        self.assertNotIn("order", fake.searches[0])

    def test_an_excluded_team_becomes_one_exclusion_per_member(self) -> None:
        repo, org, fake = self.queries(
            "--search",
            "",
            "--exclude-team",
            "org/core",
            teams={"orgs/org/teams/core/members": ["a", "b"]},
        )
        self.assertEqual((repo, org), ("-author:a -author:b",) * 2)
        self.assertEqual(len([c for c in fake.calls if c[:2] == ("api", "--paginate")]), 1)
        repo = self.queries(
            "--search",
            "author:x OR author:a",
            "--exclude-team",
            "org/core",
            teams={"orgs/org/teams/core/members": ["a"]},
        )[0]
        self.assertEqual(repo, "( ( author:x OR author:a ) -author:a )")

    def test_an_unknown_team_stops_the_run(self) -> None:
        with (
            mock.patch.object(sys, "stderr", io.StringIO()) as err,
            self.assertRaises(SystemExit) as exit_,
        ):
            self.queries("--exclude-team", "org/nope")
        self.assertEqual(exit_.exception.code, 1)
        self.assertIn("org/nope", err.getvalue())

    def test_a_team_not_given_as_org_slash_team_is_a_usage_error(self) -> None:
        with (
            mock.patch.object(sys, "stderr", io.StringIO()) as err,
            self.assertRaises(SystemExit) as exit_,
        ):
            self.run_main(FakeCli(), "--repo", "o/r", "--exclude-team", "core")
        self.assertEqual(exit_.exception.code, 2)
        self.assertIn("ORG/TEAM", err.getvalue())

    def test_explicit_prs_are_not_filtered_by_the_search(self) -> None:
        fake = FakeCli()
        self.run_main(fake, "o/r#5", "--search=-author:me")
        self.assertEqual(fake.fetched(), ["o/r#5"])

    def test_a_scan_past_the_discovery_limit_reads_the_newest_and_warns(self) -> None:
        limit = pr_status.DISCOVERY_LIMIT
        for count, scope, argv in (
            (limit + 1, "repo:o/r", ["--repo", "o/r"]),
            (limit + 1, "user:org", ["--org", "org"]),
            (limit, None, ["--repo", "o/r"]),
        ):
            entries = [
                ("o/r" if scope != "user:org" else "org/x", n, False) for n in range(1, count + 1)
            ]
            fake = FakeCli(listed=entries, searched=entries)
            with (
                mock.patch.object(pr_status, "fetch", return_value=node()) as fetch,
                mock.patch.object(sys, "stderr", io.StringIO()) as err,
            ):
                self.run_main(fake, *argv)
            self.assertEqual(
                (fetch.call_count, [f["page"] for f in fake.searches]),
                (limit, ["1", "2", "3"]),
                argv,
            )
            if scope:
                self.assertIn(
                    f"{limit + 1} open PRs match {scope}; only the newest {limit} are listed",
                    err.getvalue(),
                )
            else:
                self.assertEqual(err.getvalue(), "")

    def test_a_short_page_ends_the_scan(self) -> None:
        fake = FakeCli(listed=[("o/r", n, False) for n in range(1, 151)])
        self.run_main(fake, "--repo", "o/r")
        self.assertEqual([f["page"] for f in fake.searches], ["1", "2"])

    def test_incomplete_search_results_are_reported_once(self) -> None:
        with (
            mock.patch.object(pr_status, "fetch", return_value=node()),
            mock.patch.object(sys, "stderr", io.StringIO()) as err,
        ):
            self.run_main(
                FakeCli(listed=[("o/r", n, False) for n in range(1, 251)], incomplete=(1, 2)),
                "--repo",
                "o/r",
            )
        self.assertEqual(err.getvalue().count("search for repo:o/r timed out"), 1)

    def test_drafts_are_left_out_inside_the_search_so_they_do_not_use_up_the_limit(self) -> None:
        fake = FakeCli(listed=[("o/r", 1, True), ("o/r", 2, False)])
        self.run_main(fake, "--repo", "o/r")
        self.assertTrue(fake.searches[0]["q"].endswith(" draft:false"))
        fake = FakeCli(listed=[("o/r", 1, True), ("o/r", 2, False)])
        self.run_main(fake, "--repo", "o/r", "--include-drafts")
        self.assertNotIn("draft:", fake.searches[0]["q"])
        self.assertEqual(fake.fetched(), ["o/r#1", "o/r#2"])

    def test_a_spent_search_rate_limit_is_waited_out(self) -> None:
        fake = FakeCli(listed=[("o/r", 1, False)], rate_limited=2)
        with (
            mock.patch.object(time, "sleep") as sleep,
            mock.patch.object(sys, "stderr", io.StringIO()) as err,
            mock.patch.object(pr_status, "gh", fake),
            mock.patch.object(sys, "argv", ["pr_status.py", "--repo", "o/r"]),
            mock.patch.object(sys, "stdout", io.StringIO()),
        ):
            pr_status.main()
        self.assertEqual([c.args for c in sleep.call_args_list], [(60,), (60,)])
        self.assertEqual(fake.fetched(), ["o/r#1"])
        self.assertIn("rate limit", err.getvalue())
        with (
            mock.patch.object(sys, "stderr", io.StringIO()) as err,
            self.assertRaises(SystemExit) as exit_,
        ):
            self.run_main(FakeCli(listed=[("o/r", 1, False)], rate_limited=3), "--repo", "o/r")
        self.assertEqual(exit_.exception.code, 1)
        self.assertIn("API rate limit exceeded", err.getvalue())

    def test_drafts_found_by_a_scan_are_skipped_unless_asked_for(self) -> None:
        listed = [("o/r", 1, False), ("o/r", 2, True)]
        fake = FakeCli(listed=listed)
        self.run_main(fake, "--repo", "o/r")
        self.assertEqual(fake.fetched(), ["o/r#1"])
        fake = FakeCli(listed=listed)
        self.run_main(fake, "--repo", "o/r", "--include-drafts")
        self.assertEqual(fake.fetched(), ["o/r#1", "o/r#2"])

    def test_with_explicit_prs_repo_only_names_bare_numbers_and_is_not_scanned(self) -> None:
        fake = FakeCli(listed=[("a/b", 1, False)], searched=[("org/x", 3, False)])
        self.run_main(fake, "--repo", "a/b", "5", "c/d#9", "--org", "org")
        self.assertEqual(fake.fetched(), ["a/b#5", "c/d#9", "org/x#3"])
        self.assertEqual(
            [f["q"] for f in fake.searches], ["author:@me user:org is:pr is:open draft:false"]
        )

    def test_without_a_scope_the_current_repository_is_scanned(self) -> None:
        fake = FakeCli(listed=[("o/here", 4, False)], current="o/here")
        self.run_main(fake)
        self.assertEqual(fake.fetched(), ["o/here#4"])

    def test_a_scan_that_finds_nothing_does_not_fall_back_to_the_current_repository(self) -> None:
        for argv in (["--repo", "o/empty"], ["--org", "nobody"], ["--repo", "o/drafts"]):
            fake = FakeCli(listed=[("o/here", 4, False), ("o/drafts", 5, True)], current="o/here")
            self.run_main(fake, *argv)
            self.assertEqual(fake.fetched(), [], argv)
            self.assertNotIn(("repo", "view", "--json", "nameWithOwner"), fake.calls, argv)

    def test_a_mistyped_repository_is_an_error_not_an_empty_scan(self) -> None:
        fake = FakeCli(missing=["o/typo"])
        with (
            mock.patch.object(sys, "stderr", io.StringIO()) as err,
            self.assertRaises(SystemExit) as exit_,
        ):
            self.run_main(fake, "--repo", "o/typo", "--search=")
        self.assertEqual(exit_.exception.code, 1)
        self.assertIn("cannot be searched", err.getvalue())
        self.assertEqual(len(fake.searches), 1)

    def test_a_scan_does_not_look_the_repository_up_separately(self) -> None:
        fake = FakeCli(listed=[("o/r", 1, False)])
        self.run_main(fake, "--repo", "o/r")
        self.assertFalse([c for c in fake.calls if c[:2] == ("repo", "view")])

    def test_a_failed_scan_is_an_error_exit_not_a_traceback(self) -> None:
        with (
            mock.patch.object(
                pr_status, "discover", side_effect=RuntimeError("Could not resolve to a Repository")
            ),
            mock.patch.object(sys, "stderr", io.StringIO()) as err,
            self.assertRaises(SystemExit) as exit_,
        ):
            self.run_main(FakeCli(), "--repo", "o/typo")
        self.assertEqual(exit_.exception.code, 1)
        self.assertIn("Could not resolve to a Repository", err.getvalue())

    def test_repository_names_match_regardless_of_case(self) -> None:
        fake = FakeCli(
            listed=[("org/repo", 1, False), ("org/repo", 2, False)],
            searched=[("Org/Repo", 1, False), ("Org/Repo", 2, False)],
        )
        self.run_main(fake, "--repo", "org/repo", "--org", "Org", "--exclude", "ORG/REPO#2")
        self.assertEqual(fake.fetched(), ["org/repo#1"])

    def test_unknown_mergeability_is_read_again_only_for_an_open_pr(self) -> None:
        fake = FakeCli(
            prs={
                ("o/r", 1): node(number=1, mergeable="UNKNOWN"),
                ("o/r", 2): node(number=2, state="MERGED", mergeable="UNKNOWN"),
            }
        )
        self.run_main(fake, "o/r#1", "o/r#2")
        self.assertEqual(fake.fetched(), ["o/r#1", "o/r#1", "o/r#2"])

    def test_json_output_carries_the_summary_and_the_repository(self) -> None:
        code, out = self.run_main(
            FakeCli(prs={("o/r", 1): node(number=1)}), "o/r#1", "--format", "json"
        )
        rows = json.loads(out)
        self.assertEqual(
            (code, len(rows), rows[0]["repo"], rows[0]["number"], rows[0]["state"]),
            (0, 1, "o/r", 1, "OPEN"),
        )
        self.assertEqual(
            {
                k: rows[0][k]
                for k in (
                    "review",
                    "base",
                    "stack",
                    "stack_position",
                    "stack_size",
                    "parent",
                    "author",
                )
            },
            {
                "review": "n/a",
                "base": "main",
                "stack": None,
                "stack_position": None,
                "stack_size": None,
                "parent": None,
                "author": "me",
            },
        )

    def test_json_rows_come_in_table_order(self) -> None:
        fake = FakeCli(
            prs={
                ("o/r", 1): node(number=1, baseRefName="a", baseRef=head_of(2)),
                ("o/r", 2): node(number=2),
            }
        )
        rows = json.loads(self.run_main(fake, "o/r#1", "o/r#2", "--format", "json")[1])
        self.assertEqual([r["number"] for r in rows], [2, 1])

    def test_a_failed_read_becomes_an_error_row_and_a_failing_exit(self) -> None:
        code, out = self.run_main(FakeCli(broken=[("o/r", 2)]), "o/r#1", "o/r#2")
        self.assertEqual(code, 1)
        self.assertIn("| o/r#2 | error: gh: Could not resolve to a PullRequest |", out)
        self.assertEqual(self.run_main(FakeCli(), "o/r#1")[0], 0)

    def test_output_gh_could_not_decode_is_an_error_row_too(self) -> None:
        with mock.patch.object(
            pr_status, "fetch", side_effect=ValueError("Expecting value: line 1")
        ):
            code, out = self.run_main(FakeCli(), "o/r#1")
        self.assertEqual(code, 1)
        self.assertIn("error: Expecting value: line 1", out)


class BrokenResponses(unittest.TestCase):
    """What a response that breaks GitHub's schema costs, seen from the command line."""

    def rows(self, response: object) -> tuple[int, list[dict[str, object]]]:
        return self.rows_of(json.dumps(response))

    def rows_of(self, text: str) -> tuple[int, list[dict[str, object]]]:
        """The exit code and the JSON rows when gh prints `text` for every call."""
        answer = subprocess.CompletedProcess(["gh"], 0, text, "")
        with (
            mock.patch.object(subprocess, "run", return_value=answer),
            mock.patch.object(sys, "argv", ["pr_status.py", "o/r#7", "--format", "json"]),
            mock.patch.object(sys, "stdout", io.StringIO()) as out,
        ):
            code = pr_status.main()
        rows: list[dict[str, object]] = json.loads(out.getvalue())
        return code, rows

    def answer(self, **over: object) -> dict[str, dict[str, dict[str, dict[str, object]]]]:
        return {"data": {"repository": {"pullRequest": {**node(), **over}}}}

    def test_a_missing_field_the_row_needs_is_an_error_row_that_names_it(self) -> None:
        response = self.answer()
        del response["data"]["repository"]["pullRequest"]["title"]
        code, rows = self.rows(response)
        self.assertEqual((code, list(rows[0])), (1, ["number", "error", "repo"]))
        self.assertRegex(str(rows[0]["error"]), "^bad answer from gh: .*title.* missing")

    def test_an_answer_that_is_not_json_is_an_error_row_that_says_so(self) -> None:
        for text in ("", "<html>", '{"data": '):
            code, rows = self.rows_of(text)
            self.assertEqual(code, 1)
            self.assertIn("bad answer from gh: not JSON: ", str(rows[0]["error"]))

    def test_a_null_repository_is_an_error_row(self) -> None:
        code, rows = self.rows({"data": {"repository": None}})
        self.assertEqual(code, 1)
        self.assertEqual(
            rows[0]["error"],
            "bad answer from gh: data.repository is null, not an object",
        )

    def error(self, **over: object) -> object:
        code, rows = self.rows(self.answer(**over))
        self.assertEqual(code, 1)
        return rows[0]["error"]

    def test_a_field_of_the_wrong_type_is_an_error_row_that_names_it(self) -> None:
        at = "2026-12-10T00:00:00Z"
        passed, passing = run("e2e", "SUCCESS"), status("dco", "SUCCESS")
        said, reviewed = comment(user("rev"), at), review(user("rev"), "APPROVED", at)
        number = "a whole number"
        broken: list[tuple[Raw, str]] = [
            ({"number": None}, f"number is null, not {number}"),
            ({"number": "7"}, f'number is "7", not {number}'),
            ({"number": True}, f"number is true, not {number}"),
            ({"title": 7}, "title is 7, not text"),
            ({"isDraft": None}, "isDraft is null, not true or false"),
            ({"isDraft": 0}, "isDraft is 0, not true or false"),
            ({"reviewDecision": 1}, "reviewDecision is 1, not text"),
            ({"createdAt": "soon"}, 'createdAt is "soon", not a time'),
            ({"repository": None}, "repository is null, not an object"),
            ({"author": "me"}, 'author is "me", not an object'),
            ({"author": {"__typename": "User"}}, "author.login is missing, not text"),
            ({"author": {"login": "me"}}, "author.__typename is missing, not text"),
            ({"stack": {"number": 50, "size": 2}}, "stackEntry is null, not an object"),
            (
                {"baseRef": {"associatedPullRequests": {"nodes": [{"number": 1}]}}},
                "baseRef.associatedPullRequests.nodes[0].isCrossRepository is"
                " missing, not true or false",
            ),
            (
                {"comments": connection([{**said, "createdAt": None}])},
                "comments.nodes[0].createdAt is null, not text",
            ),
            (
                {"comments": connection([said, {**said, "body": None}])},
                "comments.nodes[1].body is null, not text",
            ),
            ({"comments": connection([None])}, "comments.nodes[0] is null, not an object"),
            ({"comments": {"nodes": []}}, "comments.pageInfo is missing, not an object"),
            (
                {"reviews": connection([{**reviewed, "state": None}])},
                "reviews.nodes[0].state is null, not text",
            ),
            (
                {"reviewThreads": connection([{"comments": {"nodes": []}}])},
                "reviewThreads.nodes[0].isResolved is missing, not true or false",
            ),
        ]
        broken += [
            ({field: None}, f"{field} is null, not text")
            for field in (
                *("title", "url", "state", "createdAt", "baseRefName", "headRefOid"),
                *("mergeable", "mergeStateStatus"),
            )
        ]
        broken += [
            ({"commits": checks(check)}, f"contexts.nodes[0].{reason}")
            for check, reason in (
                ({**passed, "name": None}, "name is null, not text"),
                ({**passed, "status": None}, "status is null, not text"),
                ({**passed, "startedAt": 5}, "startedAt is 5, not text"),
                ({**passed, "conclusion": 5}, "conclusion is 5, not text"),
                ({**passed, "checkSuite": None}, "checkSuite is null, not an object"),
                ({**passing, "context": None}, "context is null, not text"),
                ({**passing, "state": None}, "state is null, not text"),
                ({**passing, "createdAt": None}, "createdAt is null, not text"),
                (
                    {**passed, "__typename": "Check"},
                    '__typename is "Check", not CheckRun or StatusContext',
                ),
            )
        ]
        for over, reason in broken:
            with self.subTest(reason):
                self.assertEqual(self.error(**over), f"bad answer from gh: {reason}")

    def test_a_missing_field_is_an_error_row_even_where_null_is_allowed(self) -> None:
        for field in ("author", "reviewDecision", "baseRef"):
            response = self.answer()
            del response["data"]["repository"]["pullRequest"][field]
            code, rows = self.rows(response)
            self.assertEqual(code, 1)
            self.assertIn(f"bad answer from gh: {field} is missing, not ", str(rows[0]["error"]))

    def test_null_checks_that_promise_another_page_are_an_error_row(self) -> None:
        rollup = {"contexts": connection(None, "c1")}
        self.assertEqual(
            self.error(commits={"nodes": [{"commit": {"statusCheckRollup": rollup}}]}),
            "bad answer from gh: contexts.nodes is null, not a list",
        )

    def test_a_rollup_of_the_wrong_type_is_named_by_its_full_path(self) -> None:
        self.assertEqual(
            self.error(commits={"nodes": [{"commit": {"statusCheckRollup": 0}}]}),
            "bad answer from gh: commits.nodes[0].commit.statusCheckRollup is 0, not an object",
        )

    def test_a_base_branch_without_a_list_of_prs_has_no_parent(self) -> None:
        base = {"associatedPullRequests": {"nodes": None}}
        code, rows = self.rows(self.answer(baseRef=base, baseRefName="feat/a"))
        self.assertEqual((code, rows[0]["parent"]), (0, None))

    def test_a_failure_without_a_message_is_named_by_the_command(self) -> None:
        silent = subprocess.CompletedProcess(["gh"], 1, "", "")
        with (
            mock.patch.object(subprocess, "run", return_value=silent),
            self.assertRaisesRegex(RuntimeError, "^gh api user failed$"),
        ):
            pr_status.gh("api", "user")

    def test_a_connection_without_nodes_is_an_error_row(self) -> None:
        for name in pr_status.PR_CONNECTIONS:
            with self.subTest(name):
                self.assertEqual(
                    self.error(**{name: connection(None)}),
                    f"bad answer from gh: {name}.nodes is null, not a list",
                )

    def test_a_null_later_page_is_an_error_row(self) -> None:
        answers = [self.answer(comments=connection([], "c1")), self.answer(comments=None)]
        with (
            mock.patch.object(pr_status, "gh", side_effect=map(json.dumps, answers)),
            mock.patch.object(sys, "argv", ["pr_status.py", "o/r#7"]),
            mock.patch.object(sys, "stdout", io.StringIO()) as out,
        ):
            self.assertEqual(pr_status.main(), 1)
        self.assertIn(
            "error: bad answer from gh:"
            " data.repository.pullRequest.comments is null, not an object",
            out.getvalue(),
        )

    def test_what_github_may_leave_null_is_not_an_error(self) -> None:
        unknown = {**run("e2e", None, status="QUEUED"), "startedAt": None}
        code, rows = self.rows(
            self.answer(
                author=None,
                reviewDecision=None,
                baseRef=None,
                stack=None,
                stackEntry=None,
                repository={"defaultBranchRef": None},
                reviewRequests=connection([{"requestedReviewer": None}]),
                reviews=connection(
                    [{**review(user("rev"), "APPROVED", "2026-12-10T00:00:00Z"), "commit": None}]
                ),
                commits=checks({**unknown, "checkSuite": {"workflowRun": None}}),
            )
        )
        row = rows[0]
        self.assertEqual((code, row["author"], row["decision"]), (0, "ghost", None))
        self.assertEqual((row["approval"], row["stacked_on"]), ("stale", None))
        self.assertEqual((row["requested"], row["ci_pending"]), ([], ["e2e"]))

    def test_checks_without_a_list_are_no_checks(self) -> None:
        commits: list[object] = [[], None]
        for contexts in (connection(None), {}):
            commits.append([{"commit": {"statusCheckRollup": {"contexts": contexts}}}])
        for nodes in commits:
            code, rows = self.rows(self.answer(commits={"nodes": nodes}))
            self.assertEqual((code, rows[0]["ci_total"]), (0, 0))

    def test_the_words_of_a_deleted_account_count_as_a_human_other_than_the_author(self) -> None:
        at = "2026-12-10T00:00:00Z"
        code, rows = self.rows(
            self.answer(
                reviewThreads=connection(
                    [
                        {
                            **thread(user("x"), at),
                            "comments": {"nodes": [{"author": None, "state": "SUBMITTED"}]},
                        }
                    ]
                ),
                reviews=connection(
                    [{**review(user("x"), "CHANGES_REQUESTED", at), "author": None}]
                ),
                comments=connection([{**comment(user("x"), at), "author": None}]),
            )
        )
        row = rows[0]
        self.assertEqual((code, row["changes_requested"]), (0, ["ghost"]))
        self.assertEqual((row["open_threads"], row["open_comments"]), (1, 1))

    def test_the_head_and_the_date_have_the_documented_length(self) -> None:
        head = "0123456789abcdef0123456789abcdef01234567"
        row = self.rows(self.answer(headRefOid=head))[1][0]
        self.assertEqual((row["head"], row["since"]), ("0123456789ab", "2026-12-01"))

    def test_the_keys_of_a_row_come_in_the_documented_order(self) -> None:
        with open(os.path.join(os.path.dirname(__file__), "..", "SKILL.md"), encoding="utf-8") as f:
            section = f.read().partition("## JSON output")[2].partition("\n## ")[0]
        documented = re.findall(r"^\| `(\w+)` \|", section, re.MULTILINE)
        cut = self.answer(
            comments={"pageInfo": {"hasNextPage": True, "endCursor": None}, "nodes": []}
        )
        self.assertEqual(list(self.rows(cut)[1][0]), documented)
        documented.remove("incomplete")
        self.assertEqual(list(self.rows(self.answer())[1][0]), documented)

    def test_a_pr_on_the_base_branch_that_may_not_be_seen_is_passed_over(self) -> None:
        seen = {"number": 12, "isCrossRepository": False}
        for nodes in ([None, seen], [seen, None]):
            base = {"associatedPullRequests": {"nodes": nodes}}
            code, rows = self.rows(self.answer(baseRef=base, baseRefName="feat/a"))
            self.assertEqual((code, rows[0]["parent"]), (0, 12))

    def test_a_review_without_a_submission_time_is_not_counted(self) -> None:
        unsent = {**review(user("rev"), "PENDING", "", body="draft"), "submittedAt": None}
        code, rows = self.rows(self.answer(reviews=connection([unsent])))
        self.assertEqual((code, rows[0]["review"]), (0, "n/a"))

    def test_a_thread_without_a_readable_comment_is_not_open(self) -> None:
        for comments in ([], None, [None]):
            silent = {"isResolved": False, "comments": {"nodes": comments}}
            code, rows = self.rows(self.answer(reviewThreads=connection([silent])))
            self.assertEqual((code, rows[0]["open_threads"]), (0, 0))

    def test_a_pr_that_cannot_be_shown_is_an_error_row_among_the_others(self) -> None:
        broken = {
            ("o/r", 1): node(number=1, title=None),
            ("o/r", 2): node(number=2, state=None),
            ("o/r", 3): stacked(3, 1, 2, url=None),
            ("o/r", 4): node(number=4, createdAt=None),
            ("o/r", 5): node(number=5, stack={"number": 50, "size": 2}, stackEntry=None),
        }
        for argv in ([], ["--format", "json"]):
            with (
                mock.patch.object(pr_status, "gh", FakeCli(prs=broken)),
                mock.patch.object(
                    sys, "argv", ["pr_status.py", *(f"o/r#{n}" for n in range(1, 7)), *argv]
                ),
                mock.patch.object(sys, "stdout", io.StringIO()) as out,
            ):
                self.assertEqual(pr_status.main(), 1)
            if argv:
                rows = json.loads(out.getvalue())
                self.assertEqual([r["number"] for r in rows if "error" in r], [1, 2, 3, 4, 5])
                self.assertEqual(rows[5]["title"], "fix(x): y")
            else:
                lines = out.getvalue().splitlines()[2:]
                self.assertEqual(["error: " in line for line in lines], [True] * 5 + [False])

    def test_an_error_is_one_line_of_at_most_120_characters(self) -> None:
        for said, shown in (("x" * 200, "x" * 120), ("short\nsecond line\n", "short")):
            failed = subprocess.CompletedProcess(["gh"], 1, "", said)
            with (
                mock.patch.object(subprocess, "run", return_value=failed),
                mock.patch.object(sys, "argv", ["pr_status.py", "o/r#7", "--format", "json"]),
                mock.patch.object(sys, "stdout", io.StringIO()) as out,
            ):
                self.assertEqual(pr_status.main(), 1)
            self.assertEqual(json.loads(out.getvalue())[0]["error"], shown)

    def test_a_row_that_fails_to_render_is_an_error_row_among_the_others(self) -> None:
        cell_notes = pr_status.cell_notes

        def broken(s: Summary, cyclic: bool = False) -> str:
            if s["number"] == 1:
                raise LookupError("no notes")
            return cell_notes(s, cyclic)

        with (
            mock.patch.object(pr_status, "gh", FakeCli()),
            mock.patch.object(pr_status, "cell_notes", broken),
            mock.patch.object(sys, "argv", ["pr_status.py", "o/r#1", "o/r#2"]),
            mock.patch.object(sys, "stdout", io.StringIO()) as out,
        ):
            self.assertEqual(pr_status.main(), 1)
        first, second = out.getvalue().splitlines()[2:]
        self.assertIn("| o/r#1 | error: cannot read this PR: LookupError: no notes |", first)
        self.assertIn("| fix(x): y |", second)

    def test_an_error_without_a_message_is_named_by_its_type(self) -> None:
        with mock.patch.object(pr_status, "summarize", side_effect=LookupError()):
            code, rows = self.rows(self.answer())
        self.assertEqual((code, rows[0]["error"]), (1, "cannot read this PR: LookupError: "))

    def test_a_scan_answered_with_something_other_than_json_is_an_error_exit(self) -> None:
        with (
            mock.patch.object(pr_status, "gh", return_value="<html>"),
            mock.patch.object(sys, "argv", ["pr_status.py", "--repo", "o/r"]),
            mock.patch.object(sys, "stderr", io.StringIO()) as err,
            self.assertRaises(SystemExit) as exit_,
        ):
            pr_status.main()
        self.assertEqual(exit_.exception.code, 1)
        self.assertIn("error: bad answer from gh: not JSON: Expecting value", err.getvalue())


class Script(unittest.TestCase):
    def test_run_as_a_program_it_exits_with_the_code_of_main(self) -> None:
        nothing = json.dumps({"total_count": 0, "incomplete_results": False, "items": []})
        answer = subprocess.CompletedProcess(["gh"], 0, nothing, "")
        with (
            mock.patch.object(subprocess, "run", return_value=answer),
            mock.patch.object(sys, "argv", ["pr_status.py", "--repo", "o/r", "--format", "json"]),
            mock.patch.object(sys, "stdout", io.StringIO()) as out,
            self.assertRaises(SystemExit) as exit_,
        ):
            runpy.run_path(pr_status.__file__, run_name="__main__")
        self.assertEqual((exit_.exception.code, out.getvalue()), (0, "[]\n"))


class BrokenDiscovery(unittest.TestCase):
    PAGE: ClassVar[dict[str, object]] = {
        "total_count": 1,
        "incomplete_results": False,
        "items": [{"number": 1, "repository_url": "https://api.github.com/repos/o/r"}],
    }

    def failure(self, answer: object, *argv: str) -> str:
        """The message on stderr when gh answers every call with `answer`."""
        with (
            mock.patch.object(pr_status, "gh", return_value=json.dumps(answer)),
            mock.patch.object(sys, "argv", ["pr_status.py", *argv]),
            mock.patch.object(sys, "stderr", io.StringIO()) as err,
            self.assertRaises(SystemExit) as exit_,
        ):
            pr_status.main()
        self.assertEqual(exit_.exception.code, 1)
        return err.getvalue()

    def test_a_search_page_of_the_wrong_shape_is_an_error_exit_that_names_the_field(self) -> None:
        item = {"number": 1, "repository_url": "https://api.github.com/repos/o/r"}
        broken: list[tuple[object, str]] = [
            (None, "null, not an object"),
            ([], "[], not an object"),
            ({**self.PAGE, "items": None}, "items is null, not a list"),
            ({**self.PAGE, "total_count": None}, "total_count is null, not a whole"),
            ({**self.PAGE, "total_count": True}, "total_count is true, not a whole number"),
            ({**self.PAGE, "incomplete_results": 1}, "incomplete_results is 1, not true or false"),
            ({**self.PAGE, "items": [item, None]}, "items[1] is null, not an object"),
            (
                {**self.PAGE, "items": [{"number": 1}]},
                "items[0].repository_url is missing, not text",
            ),
            (
                {**self.PAGE, "items": [{**item, "repository_url": "https://example.com"}]},
                'items[0].repository_url is "https://example.com", not the address of a repo',
            ),
            (
                {**self.PAGE, "items": [{**item, "number": "1"}]},
                'items[0].number is "1", not a whole number',
            ),
        ]
        for page, reason in broken:
            with self.subTest(reason):
                self.assertIn(
                    f"error: bad answer from gh: {reason}",
                    self.failure(page, "--repo", "o/r"),
                )

    def test_a_current_repository_without_a_name_is_an_error_exit(self) -> None:
        self.assertIn("nameWithOwner is null, not text", self.failure({"nameWithOwner": None}))


def head_of(*numbers: int, elsewhere: Iterable[int] = ()) -> object:
    """A base ref that is the head branch of the given open PRs.

    Those into other repositories come first.
    """
    nodes = [{"number": n, "isCrossRepository": True} for n in elsewhere]
    return {
        "associatedPullRequests": {
            "nodes": nodes + [{"number": n, "isCrossRepository": False} for n in numbers]
        }
    }


def stacked(
    number: int,
    position: int,
    size: int,
    stack: int = 50,
    base: str = "main",
    parent: int | None = None,
    **over: object,
) -> Raw:
    return node(
        number=number,
        baseRefName=base,
        baseRef=head_of(parent) if parent else head_of(),
        stack={"number": stack, "size": size},
        stackEntry={"position": position},
        **over,
    )


def native(number: int, server: str = "https://github.com") -> str:
    return f"[{number}]({server}/o/r/stack/{number})"


def manual(number: int) -> str:
    return f"[#{number}](https://github.com/o/r/pull/{number})"


class Stacks(unittest.TestCase):
    def stack_cells(self, *nodes: Raw) -> list[str]:
        header, _, *lines = pr_status.render(
            [("o/r", summarize(n, NOW)) for n in nodes]
        ).splitlines()
        column = header.split(" | ").index("Stack")
        return [line.split(" | ")[column] for line in lines]

    def test_base_other_than_the_default_branch_is_noted(self) -> None:
        self.assertEqual(
            summarize(node(baseRefName="feat/parent"), NOW)["stacked_on"], "feat/parent"
        )
        self.assertIsNone(summarize(node(), NOW)["stacked_on"])

    def test_a_native_stack_keeps_its_number_position_and_parent_in_the_data(self) -> None:
        s = summarize(stacked(5600, 4, 4, stack=5601, base="feat/a", parent=5594), NOW)
        self.assertEqual(
            (s["stack"], s["stack_position"], s["stack_size"], s["parent"]), (5601, 4, 4, 5594)
        )

    def test_every_row_of_a_native_stack_shows_only_its_number(self) -> None:
        self.assertEqual(
            self.stack_cells(
                stacked(5594, 3, 4, stack=5601),
                stacked(5600, 4, 4, stack=5601, base="feat/a", parent=5594),
            ),
            [native(5601)] * 2,
        )

    def test_a_pr_on_the_branch_of_another_open_pr_is_a_manual_stack(self) -> None:
        s = summarize(node(baseRefName="feat/a", baseRef=head_of(12)), NOW)
        self.assertEqual((s["stack"], s["parent"]), (None, 12))
        self.assertEqual(
            self.stack_cells(node(baseRefName="feat/a", baseRef=head_of(12))), [manual(12)]
        )
        self.assertNotIn("base", pr_status.cell_notes(s))

    def test_a_base_branch_without_an_open_pr_is_not_a_stack(self) -> None:
        s = summarize(node(baseRefName="release-1.2", baseRef=head_of()), NOW)
        self.assertIsNone(s["parent"])
        self.assertEqual(
            self.stack_cells(node(baseRefName="release-1.2", baseRef=head_of()), stacked(8, 1, 2)),
            ["—", native(50)],
        )
        self.assertIn("base release-1.2", pr_status.cell_notes(s))

    def test_a_native_stack_on_a_branch_without_an_open_pr_keeps_its_base_in_notes(self) -> None:
        self.assertIn(
            "base release-1.2",
            pr_status.cell_notes(summarize(stacked(8, 1, 2, base="release-1.2"), NOW)),
        )

    def test_an_open_pr_into_another_repository_is_not_a_parent(self) -> None:
        s = summarize(node(baseRefName="release-1.2", baseRef=head_of(elsewhere=[5])), NOW)
        self.assertIsNone(s["parent"])
        self.assertIn("base release-1.2", pr_status.cell_notes(s))
        self.assertEqual(
            summarize(node(baseRefName="feat/a", baseRef=head_of(12, elsewhere=[5])), NOW)[
                "parent"
            ],
            12,
        )

    def test_an_open_pr_from_the_default_branch_is_not_a_parent(self) -> None:
        s = summarize(node(baseRef=head_of(3)), NOW)
        self.assertIsNone(s["parent"])

    def test_the_stack_column_appears_only_when_a_row_is_stacked(self) -> None:
        plain = summarize(node(), NOW)
        self.assertEqual(
            pr_status.render([("o/r", plain)]).splitlines()[0],
            "| PR | Title | Waiting | Rev | CI | Conflict | Unanswered | Notes |",
        )
        rows: list[tuple[str, Summary | ErrorRow]] = [
            ("o/r", plain),
            ("o/r", summarize(stacked(8, 1, 2), NOW)),
            ("o/r", {"number": 9, "error": "x"}),
        ]
        lines = pr_status.render(rows).splitlines()
        self.assertEqual(
            lines[0], "| PR | Title | Stack | Waiting | Rev | CI | Conflict | Unanswered | Notes |"
        )
        self.assertEqual({line.count(" | ") for line in lines}, {8})
        self.assertIn("| — |", lines[2])

    def test_every_row_of_a_manual_stack_shows_its_lowest_pr_once_a_pr_above_it_is_listed(
        self,
    ) -> None:
        self.assertEqual(
            self.stack_cells(
                node(number=1),
                node(number=2, baseRefName="feat/a", baseRef=head_of(1)),
                node(number=3, baseRefName="feat/b", baseRef=head_of(2)),
            ),
            [manual(1)] * 3,
        )
        self.assertNotIn("Stack", pr_status.render([("o/r", summarize(node(number=1), NOW))]))

    def test_a_manual_stack_on_an_open_pr_outside_the_table_shows_that_pr(self) -> None:
        self.assertEqual(
            self.stack_cells(
                node(number=2, baseRefName="feat/a", baseRef=head_of(1)),
                node(number=3, baseRefName="feat/b", baseRef=head_of(2)),
            ),
            [manual(1)] * 2,
        )

    def test_a_manual_pr_on_top_of_a_native_stack_shows_the_native_number(self) -> None:
        self.assertEqual(
            self.stack_cells(
                stacked(14, 1, 2),
                stacked(11, 2, 2, parent=14, base="feat/a"),
                node(number=10, baseRefName="feat/b", baseRef=head_of(11)),
            ),
            [native(50)] * 3,
        )

    def test_the_stack_link_points_at_the_server_the_pr_lives_on(self) -> None:
        self.assertEqual(
            self.stack_cells(stacked(8, 1, 2, url="https://ghe.example.com/o/r/pull/8")),
            [native(50, server="https://ghe.example.com")],
        )
        self.assertEqual(
            self.stack_cells(
                node(number=1, url="https://ghe.example.com/o/r/pull/1"),
                node(
                    number=2,
                    baseRefName="feat/a",
                    baseRef=head_of(1),
                    url="https://ghe.example.com/o/r/pull/2",
                ),
            ),
            ["[#1](https://ghe.example.com/o/r/pull/1)"] * 2,
        )

    def test_the_bottom_of_a_manual_stack_on_another_branch_keeps_its_base_in_notes(self) -> None:
        bottom = summarize(node(number=1, baseRefName="release-1.2", baseRef=head_of()), NOW)
        top = summarize(node(number=2, baseRefName="feat/a", baseRef=head_of(1)), NOW)
        _, _, bottom_row, top_row = pr_status.render([("o/r", bottom), ("o/r", top)]).splitlines()
        self.assertIn(f"| {manual(1)} |", bottom_row)
        self.assertIn("base release-1.2", bottom_row)
        self.assertNotIn("base", top_row)


class Order(unittest.TestCase):
    def numbers(self, *nodes: Raw) -> list[int | None]:
        rows: list[tuple[str, Summary | ErrorRow]] = [("o/r", summarize(n, NOW)) for n in nodes]
        return [s["number"] for _, s in pr_status.stack_order(rows)]

    def test_a_native_stack_runs_from_the_trunk_up_where_its_first_pr_stands(self) -> None:
        self.assertEqual(
            self.numbers(
                node(number=10),
                stacked(11, 2, 2, parent=14, base="feat/a"),
                node(number=12),
                stacked(14, 1, 2),
            ),
            [10, 14, 11, 12],
        )

    def test_a_manual_stack_is_ordered_by_its_chain_of_bases(self) -> None:
        self.assertEqual(
            self.numbers(
                node(number=20, baseRefName="b", baseRef=head_of(21)),
                node(number=21, baseRefName="a", baseRef=head_of(23)),
                node(number=22),
                node(number=23),
            ),
            [23, 21, 20, 22],
        )

    def test_a_manual_pr_on_top_of_a_native_stack_comes_after_its_top(self) -> None:
        self.assertEqual(
            self.numbers(
                node(number=10, baseRefName="feat/b", baseRef=head_of(11)),
                stacked(11, 2, 2, parent=14, base="feat/a"),
                stacked(14, 1, 2),
            ),
            [14, 11, 10],
        )

    def test_prs_on_the_same_open_pr_outside_the_table_stay_together(self) -> None:
        self.assertEqual(
            self.numbers(
                node(number=5, baseRefName="feat/a", baseRef=head_of(1)),
                node(number=6),
                node(number=7, baseRefName="feat/a", baseRef=head_of(1)),
            ),
            [5, 7, 6],
        )

    def test_a_manual_stack_missing_a_middle_pr_is_two_groups_named_after_their_lowest_prs(
        self,
    ) -> None:
        rows: list[tuple[str, Summary | ErrorRow]] = [
            ("o/r", summarize(n, NOW))
            for n in (
                node(number=30),
                node(number=31, baseRefName="a", baseRef=head_of(30)),
                node(number=40),
                node(number=33, baseRefName="c", baseRef=head_of(32)),
            )
        ]
        table = pr_status.render(pr_status.stack_order(rows)).splitlines()[2:]
        self.assertEqual(
            [line.split(" | ")[2] for line in table], [manual(30), manual(30), "—", manual(32)]
        )

    def test_a_stack_with_a_member_missing_from_the_table_stays_together(self) -> None:
        self.assertEqual(
            self.numbers(
                stacked(30, 1, 3), node(number=31), stacked(33, 3, 3, parent=32, base="feat/b")
            ),
            [30, 33, 31],
        )

    def test_bases_that_point_at_each_other_do_not_loop(self) -> None:
        self.assertEqual(
            self.numbers(
                node(number=1, baseRefName="b", baseRef=head_of(2)),
                node(number=2, baseRefName="a", baseRef=head_of(1)),
            ),
            [1, 2],
        )

    def test_the_same_numbers_in_two_repositories_are_different_stacks(self) -> None:
        rows: list[tuple[str, Summary | ErrorRow]] = [
            ("o/a", summarize(stacked(1, 2, 2, parent=2, base="x"), NOW)),
            ("o/b", summarize(node(number=3), NOW)),
            ("o/b", summarize(stacked(2, 1, 2), NOW)),
        ]
        self.assertEqual(
            [(r, s["number"]) for r, s in pr_status.stack_order(rows)],
            [("o/a", 1), ("o/b", 3), ("o/b", 2)],
        )

    def test_error_rows_keep_their_place(self) -> None:
        rows: list[tuple[str, Summary | ErrorRow]] = [
            ("o/r", {"number": 1, "error": "x"}),
            ("o/r", summarize(node(number=2), NOW)),
        ]
        self.assertEqual(pr_status.stack_order(rows), rows)


class NativeOnAnotherPr(unittest.TestCase):
    """Native stacks on the head branch of another PR, read as (number, label) from the table."""

    def table(self, *nodes: Raw | int, repo: str = "o/r") -> list[tuple[int, str]]:
        """A bare number is an error row."""
        rows: list[tuple[str, Summary | ErrorRow]] = [
            (repo, {"number": n, "error": "x"} if isinstance(n, int) else summarize(n, NOW))
            for n in nodes
        ]
        return self.cells(rows)

    def cells(self, rows: list[tuple[str, Summary | ErrorRow]]) -> list[tuple[int, str]]:
        header, _, *lines = pr_status.render(pr_status.stack_order(rows)).splitlines()
        column = header.split(" | ").index("Stack")
        found = []
        for line in lines:
            number = re.search(r"#(\d+)", line)
            assert number
            found.append((int(number[1]), line.split(" | ")[column].strip()))
        return found

    def plain(self, number: int, parent: int) -> Raw:
        return node(number=number, baseRefName=f"head-{parent}", baseRef=head_of(parent))

    def test_the_stack_follows_the_plain_pr_and_takes_its_label(self) -> None:
        self.assertEqual(
            self.table(
                stacked(3, 2, 2, base="head-8", parent=8),
                node(number=4),
                node(number=5),
                stacked(8, 1, 2, base="head-5", parent=5),
            ),
            [(5, manual(5)), (8, manual(5)), (3, manual(5)), (4, "—")],
        )

    def test_a_missing_middle_member_does_not_split_the_stack(self) -> None:
        self.assertEqual(
            self.table(
                node(number=5),
                stacked(8, 1, 3, base="head-5", parent=5),
                stacked(9, 3, 3, base="head-88", parent=88),
            ),
            [(5, manual(5)), (8, manual(5)), (9, manual(5))],
        )

    def test_a_stack_whose_bottom_is_missing_keeps_its_own_label(self) -> None:
        self.assertEqual(
            self.table(
                node(number=5),
                stacked(8, 2, 3, base="head-88", parent=88),
                stacked(9, 3, 3, base="head-8", parent=8),
            ),
            [(5, "—"), (8, native(50)), (9, native(50))],
        )

    def test_a_plain_pr_on_top_of_the_stack_comes_after_it(self) -> None:
        self.assertEqual(
            self.table(
                node(number=5),
                self.plain(6, 9),
                stacked(8, 1, 2, base="head-5", parent=5),
                stacked(9, 2, 2, base="head-8", parent=8),
            ),
            [(5, manual(5)), (8, manual(5)), (9, manual(5)), (6, manual(5))],
        )

    def test_a_plain_pr_on_the_middle_of_a_stack_goes_inside_it_until_the_stack_joins(self) -> None:
        on_the_middle = self.plain(3, 8)
        upper = stacked(9, 2, 2, base="head-8", parent=8)
        self.assertEqual(
            self.table(on_the_middle, stacked(8, 1, 2), upper),
            [(n, native(50)) for n in (8, 3, 9)],
        )
        joined = stacked(8, 1, 2, base="head-5", parent=5)
        self.assertEqual(
            self.table(on_the_middle, node(number=5), joined, upper),
            [(n, manual(5)) for n in (5, 8, 9, 3)],
        )

    def test_the_label_names_an_open_pr_under_the_plain_one(self) -> None:
        self.assertEqual(
            self.table(self.plain(5, 2), stacked(8, 1, 1, base="head-5", parent=5)),
            [(5, manual(2)), (8, manual(2))],
        )

    def test_two_stacks_on_one_plain_pr_each_stay_in_one_piece(self) -> None:
        self.assertEqual(
            self.table(
                node(number=5),
                stacked(10, 1, 2, stack=70, base="head-5", parent=5),
                stacked(11, 1, 2, stack=60, base="head-5", parent=5),
                stacked(12, 2, 2, stack=70, base="head-10", parent=10),
                stacked(13, 2, 2, stack=60, base="head-11", parent=11),
                self.plain(14, 5),
            ),
            [(n, manual(5)) for n in (5, 14, 11, 13, 10, 12)],
        )

    def test_a_stack_on_a_plain_pr_on_another_stack_leaves_that_one_in_one_piece(self) -> None:
        self.assertEqual(
            self.table(
                stacked(1, 1, 4, stack=60),
                stacked(2, 2, 4, stack=60, base="head-1", parent=1),
                stacked(3, 3, 4, stack=60, base="head-2", parent=2),
                stacked(4, 4, 4, stack=60, base="head-3", parent=3),
                self.plain(5, 1),
                stacked(6, 1, 1, stack=70, base="head-5", parent=5),
            ),
            [(n, native(60)) for n in (1, 2, 3, 4, 5, 6)],
        )

    def test_a_stack_directly_on_another_stack_follows_it_and_takes_its_label(self) -> None:
        lower = stacked(39, 1, 1, stack=60)
        upper = stacked(4, 1, 1, stack=70, base="head-39", parent=39)
        self.assertEqual(self.table(upper, lower), [(39, native(60)), (4, native(60))])
        lower = stacked(39, 1, 1, stack=60, base="head-5", parent=5)
        self.assertEqual(
            self.table(upper, node(number=5), lower),
            [(5, manual(5)), (39, manual(5)), (4, manual(5))],
        )

    def test_a_stack_on_the_middle_of_another_stack_leaves_that_one_in_one_piece(self) -> None:
        self.assertEqual(
            self.table(
                stacked(1, 1, 2, stack=50, base="head-6", parent=6),
                stacked(2, 2, 2, stack=50, base="head-1", parent=1),
                stacked(6, 2, 4, stack=60, base="head-88", parent=88),
                stacked(7, 3, 4, stack=60, base="head-6", parent=6),
                stacked(8, 4, 4, stack=60, base="head-7", parent=7),
            ),
            [(n, native(60)) for n in (6, 7, 8, 1, 2)],
        )

    def layout(self, rng: random.Random) -> list[Raw]:
        """Plain PRs and native stacks, each on one made before it or on the trunk; some are cut."""
        numbers = rng.sample(range(1, 40), rng.randint(2, 12))
        stacks = rng.sample(range(50, 90), len(numbers))
        made: list[Raw] = []
        below: list[int] = []
        while numbers:
            parent = rng.choice(below) if below and rng.random() < 0.7 else None
            size = rng.randint(1, min(4, len(numbers)))
            stack = stacks.pop() if rng.random() < 0.6 else None
            for position in range(1, size + 1) if stack else (1,):
                number = numbers.pop()
                base = f"head-{parent}" if parent else "main"
                if stack:
                    made.append(stacked(number, position, size, stack, base=base, parent=parent))
                else:
                    made.append(self.plain(number, parent) if parent else node(number=number))
                below.append(number)
                parent = number
        return [pr for pr in made if rng.random() < 0.8]

    def test_no_pr_is_listed_above_the_pr_it_sits_on_or_under_another_label(self) -> None:
        rng = random.Random(1)
        pairs = 0
        for _ in range(500):
            rows: list[tuple[str, Summary | ErrorRow]] = [
                ("o/r", summarize(pr, NOW)) for pr in self.layout(rng)
            ]
            if not any(pr_status.in_stack(s) for _, s in rows if "error" not in s):
                continue
            rows.sort(key=lambda row: row[1]["number"])
            table = self.cells(rows)
            at = {number: i for i, (number, _) in enumerate(table)}
            for _, s in rows:
                if "error" in s or s["parent"] not in at:
                    continue
                pairs += 1
                parent, child = at[s["parent"]], at[s["number"]]
                with self.subTest(table=table, child=s["number"], parent=s["parent"]):
                    self.assertLess(parent, child)
                    self.assertEqual(table[parent][1], table[child][1])
        self.assertGreater(pairs, 1000)

    def circle(self, *nodes: Raw) -> tuple[list[tuple[int, str]], list[bool]]:
        """The cells, and for each line whether it has the note about the circle."""
        rows: list[tuple[str, Summary | ErrorRow]] = [("o/r", summarize(n, NOW)) for n in nodes]
        lines = pr_status.render(pr_status.stack_order(rows)).splitlines()[2:]
        return self.cells(rows), ["runs in a circle" in line for line in lines]

    def test_bases_that_run_in_a_circle_leave_the_stack_alone_and_are_noted(self) -> None:
        self.assertEqual(
            self.circle(
                node(number=1),
                self.plain(5, 9),
                stacked(8, 1, 2, base="head-5", parent=5),
                stacked(9, 2, 2, base="head-8", parent=8),
            ),
            (
                [(1, "—"), (8, native(50)), (9, native(50)), (5, native(50))],
                [False, True, True, True],
            ),
        )

    def test_stacks_on_each_other_in_a_circle_keep_their_labels_and_are_noted(self) -> None:
        self.assertEqual(
            self.circle(
                node(number=1),
                stacked(8, 1, 1, stack=60, base="head-9", parent=9),
                stacked(9, 1, 1, stack=70, base="head-8", parent=8),
            ),
            ([(1, "—"), (8, native(60)), (9, native(70))], [False, True, True]),
        )

    def test_a_stack_that_stands_on_its_own_top_is_noted(self) -> None:
        self.assertEqual(
            self.circle(
                stacked(8, 1, 2, base="head-9", parent=9),
                stacked(9, 2, 2, base="head-8", parent=8),
            ),
            ([(8, native(50)), (9, native(50))], [True, True]),
        )

    def test_the_same_stack_number_in_two_repositories_is_two_stacks(self) -> None:
        def both(repo: str) -> list[tuple[str, Summary | ErrorRow]]:
            upper = stacked(8, 1, 1, base="head-5", parent=5)
            return [(repo, summarize(n, NOW)) for n in (node(number=5), upper)]

        rows = both("o/a") + both("o/b")
        self.assertEqual(pr_status.stack_order(rows), rows)
        only_upper = [both("o/a")[0], both("o/b")[1]]
        self.assertEqual(self.cells(only_upper), [(5, "—"), (8, native(50))])

    def test_an_error_row_inside_the_stack_keeps_its_place(self) -> None:
        self.assertEqual(
            self.table(
                node(number=5),
                7,
                stacked(8, 1, 3, base="head-5", parent=5),
                9,
                stacked(10, 3, 3, base="head-9", parent=9),
            ),
            [(5, manual(5)), (8, manual(5)), (10, manual(5)), (7, ""), (9, "")],
        )


class ReviewState(unittest.TestCase):
    def state(self, *reviews: Raw, **over: object) -> tuple[str, str]:
        s = summarize(node(reviews={"nodes": list(reviews)}, **over), NOW)
        return s["review"], pr_status.cell_review(s)

    def test_a_change_request_outweighs_an_approval_of_an_older_commit(self) -> None:
        at = "2026-12-10T00:00:00Z"
        cell = self.state(
            review(user("a"), "APPROVED", at, commit="b" * 40),
            review(user("b"), "CHANGES_REQUESTED", at),
        )
        self.assertEqual(cell, ("not ok", "\N{CROSS MARK}"))

    def test_bot_reviews_and_my_own_reviews_leave_the_state_na(self) -> None:
        self.assertEqual(self.state(), ("n/a", "\N{HEAVY MINUS SIGN}"))
        self.assertEqual(
            self.state(
                review(bot("rabbit"), "COMMENTED", "2026-12-10T00:00:00Z", body="x"),
                review(bot("rabbit"), "APPROVED", "2026-12-10T01:00:00Z"),
                review(bot("rabbit"), "CHANGES_REQUESTED", "2026-12-10T02:00:00Z"),
                review(user("me"), "COMMENTED", "2026-12-11T00:00:00Z", body="y"),
            ),
            ("n/a", "\N{HEAVY MINUS SIGN}"),
        )

    def test_an_approval_on_the_head_is_ok(self) -> None:
        self.assertEqual(
            self.state(review(user("rev"), "APPROVED", "2026-12-10T00:00:00Z")), ("ok", "✅")
        )

    def test_an_approval_on_an_older_commit_says_so(self) -> None:
        self.assertEqual(
            self.state(review(user("rev"), "APPROVED", "2026-12-10T00:00:00Z", commit="b" * 40)),
            ("ok", "✓"),
        )

    def test_a_standing_change_request_outweighs_approvals(self) -> None:
        self.assertEqual(
            self.state(
                review(user("lead"), "APPROVED", "2026-12-10T00:00:00Z"),
                review(user("rev"), "CHANGES_REQUESTED", "2026-12-11T00:00:00Z"),
            ),
            ("not ok", "❌"),
        )

    def test_plain_comment_reviews_are_comment_even_without_a_body(self) -> None:
        self.assertEqual(
            self.state(review(user("rev"), "COMMENTED", "2026-12-10T00:00:00Z")), ("comment", "💬")
        )

    def test_a_dismissed_approval_leaves_a_review_but_no_approval(self) -> None:
        s = summarize(
            node(
                reviews={
                    "nodes": [
                        review(user("rev"), "APPROVED", "2026-12-10T00:00:00Z", commit="b" * 40),
                        review(user("rev"), "DISMISSED", "2026-12-11T00:00:00Z"),
                    ]
                }
            ),
            NOW,
        )
        self.assertEqual((s["approval"], s["review"]), (None, "comment"))


class Notes(unittest.TestCase):
    def notes(self, *reviews: Raw, **over: object) -> str:
        return pr_status.cell_notes(summarize(node(reviews={"nodes": list(reviews)}, **over), NOW))

    def test_a_github_decision_that_matches_the_review_column_is_left_out(self) -> None:
        self.assertEqual(
            self.notes(
                review(user("rev"), "APPROVED", "2026-12-10T00:00:00Z", commit="b" * 40),
                reviewDecision="APPROVED",
            ),
            "—",
        )
        self.assertEqual(
            self.notes(
                review(user("rev"), "CHANGES_REQUESTED", "2026-12-10T00:00:00Z"),
                reviewDecision="CHANGES_REQUESTED",
            ),
            "—",
        )
        self.assertEqual(self.notes(review(user("rev"), "COMMENTED", "2026-12-10T00:00:00Z")), "—")
        self.assertEqual(self.notes(reviewDecision=None), "—")

    def test_a_github_decision_that_disagrees_with_the_review_column_is_noted(self) -> None:
        self.assertEqual(
            self.notes(review(user("rev"), "APPROVED", "2026-12-10T00:00:00Z")), "REVIEW_REQUIRED"
        )
        self.assertEqual(
            self.notes(
                review(bot("ci"), "APPROVED", "2026-12-10T00:00:00Z"), reviewDecision="APPROVED"
            ),
            "APPROVED",
        )

    def test_draft_and_paused_bot_reviews_are_noted(self) -> None:
        self.assertEqual(
            self.notes(
                isDraft=True,
                comments={
                    "nodes": [
                        comment(bot("coderabbitai"), "2026-12-10T00:00:00Z", body=Comments.PAUSED)
                    ]
                },
            ),
            "draft; bot reviews paused",
        )


class FakeGh:
    """Answers `gh api graphql` with the first read, then with queued later pages."""

    def __init__(self, first: object, pages: Iterable[object] = ()) -> None:
        self.first, self.pages = first, list(pages)
        self.calls: list[dict[str, tuple[str, str]]] = []

    def __call__(self, *args: str) -> str:
        variables: dict[str, tuple[str, str]] = {}
        for i in range(2, len(args), 2):
            flag, pair = args[i : i + 2]
            key, value = pair.split("=", 1)
            variables[key] = (flag, value)
        self.calls.append(variables)
        data = self.first if "after" not in variables else self.pages.pop(0)
        return json.dumps({"data": {"repository": data}})


class Fetch(unittest.TestCase):
    def use(self, gh: Callable[..., str]) -> None:
        patched = mock.patch.object(pr_status, "gh", gh)
        patched.start()
        self.addCleanup(patched.stop)

    def first_read(self, **over: object) -> Raw:
        return {"pullRequest": node(**over)}

    def test_later_pages_of_a_connection_are_read_and_appended(self) -> None:
        fake = FakeGh(
            self.first_read(
                reviewThreads=connection([thread(user("rev"), "2026-12-10T00:00:00Z")], "t1")
            ),
            [
                {
                    "pullRequest": {
                        "reviewThreads": connection([thread(user("rev"), "2026-12-11T00:00:00Z")])
                    }
                }
            ],
        )
        self.use(fake)
        pr = pr_status.fetch("o/r", 7)
        self.assertEqual(len(pr.threads), 2)
        self.assertEqual(fake.calls[1]["after"], ("--raw-field", "t1"))
        self.assertIn("reviewThreads(first: 100, after: $after)", fake.calls[1]["query"][1])

    def test_each_connection_is_paged_by_a_query_of_its_own(self) -> None:
        rev, at, later = user("rev"), "2026-12-10T00:00:00Z", "2026-12-11T00:00:00Z"
        items: dict[str, list[object]] = {
            "reviewRequests": [{"requestedReviewer": user(n)} for n in ("rev", "other")],
            "reviewThreads": [thread(rev, at), thread(rev, later, resolved=True)],
            "reviews": [review(rev, "COMMENTED", at, body="why?"), review(rev, "APPROVED", later)],
            "comments": [comment(rev, at), comment(rev, later)],
        }
        self.assertEqual(list(items), list(pr_status.PR_CONNECTIONS))
        for name, (first, second) in items.items():
            with self.subTest(name):
                fake = FakeGh(
                    self.first_read(**{name: connection([first], "c1")}),
                    [{"pullRequest": {name: connection([second, first])}}],
                )
                at_once = FakeGh(self.first_read(**{name: connection([first, second, first])}))
                with mock.patch.object(pr_status, "gh", at_once):
                    whole = pr_status.fetch("o/r", 7)
                with mock.patch.object(pr_status, "gh", fake):
                    self.assertEqual(pr_status.fetch("o/r", 7), whole)
                self.assertEqual(len(fake.calls), 2)
                self.assertIn(f"{{ {name}(first: 100, after: $after)", fake.calls[1]["query"][1])

    def endless(self, name: str, cursors: Iterator[str | None]) -> tuple[int, Summary]:
        """The calls and the row for a PR where every page of `name` promises another one."""
        calls = 0

        def answer(*args: str) -> str:
            nonlocal calls
            calls += 1
            if calls > 300:
                raise AssertionError("the paging does not end")
            page = {
                "pageInfo": {"hasNextPage": True, "endCursor": next(cursors)},
                "nodes": [run("lint", "SUCCESS")] if name == "checks" else [],
            }
            commit = {"statusCheckRollup": {"contexts": page}}
            part = (
                {"commits": {"nodes": [{"commit": commit}]}} if name == "checks" else {name: page}
            )
            repository = {"pullRequest": {**node(), **part}, "object": commit}
            return json.dumps({"data": {"repository": repository}})

        with mock.patch.object(pr_status, "gh", answer):
            row = pr_status.summarize(pr_status.fetch("o/r", 7), NOW)
        return calls, row

    def test_paging_stops_on_a_cursor_that_leads_nowhere_new(self) -> None:
        labels = {
            "reviewRequests": "requested reviewers",
            "reviewThreads": "review threads",
            "reviews": "reviews",
            "comments": "comments",
            "checks": "checks",
        }
        for name, label in labels.items():
            for cursor, expected in (("same", 2), (None, 1)):
                with self.subTest(name, cursor=cursor):
                    calls, s = self.endless(name, itertools.repeat(cursor))
                    self.assertEqual((calls, s.get("incomplete")), (expected, [label]))
                    self.assertEqual(pr_status.cell_notes(s), f"not read to the end: {label}")

    def test_paging_stops_at_the_page_limit(self) -> None:
        calls, s = self.endless("comments", map(str, itertools.count()))
        self.assertEqual((calls, s.get("incomplete")), (100, ["comments"]))

    def test_a_row_read_to_the_end_does_not_mention_it(self) -> None:
        self.assertNotIn("incomplete", summarize(node(), NOW))

    def test_later_pages_of_checks_are_read_from_the_head_commit(self) -> None:
        rollup = {"contexts": connection([run("lint", "SUCCESS")], "c1")}
        first = self.first_read(commits={"nodes": [{"commit": {"statusCheckRollup": rollup}}]})
        fake = FakeGh(
            first,
            [{"object": {"statusCheckRollup": {"contexts": connection([run("e2e", "FAILURE")])}}}],
        )
        self.use(fake)
        pr = pr_status.fetch("o/r", 7)
        self.assertEqual(pr_status.summarize(pr, NOW)["ci_failing"], ["e2e"])
        self.assertEqual(fake.calls[1]["head"], ("--raw-field", HEAD))
        self.assertIn("object(oid: $head)", fake.calls[1]["query"][1])

    def test_a_single_page_costs_one_call(self) -> None:
        fake = FakeGh(self.first_read())
        self.use(fake)
        pr_status.fetch("o/r", 7)
        self.assertEqual(len(fake.calls), 1)

    def test_a_server_without_stacks_is_read_without_the_stack_fields_from_then_on(self) -> None:
        attempts: list[bool] = []

        class OldServer(FakeGh):
            def __call__(self, *args: str) -> str:
                attempts.append("stackEntry" in args[3])
                if attempts[-1]:
                    raise RuntimeError("gh: Field 'stack' doesn't exist on type 'PullRequest'")
                return super().__call__(*args)

        self.use(OldServer(self.first_read()))
        with mock.patch.object(pr_status, "STACK_FIELDS", pr_status.STACK_FIELDS):
            pr = pr_status.fetch("o/r", 7)
            pr_status.fetch("o/r", 8)
        self.assertEqual(attempts, [True, False, False])
        self.assertEqual(
            (pr_status.summarize(pr, NOW)["stack"], pr_status.summarize(pr, NOW)["parent"]),
            (None, None),
        )

    def test_other_read_errors_are_not_taken_for_a_server_without_stacks(self) -> None:
        def broken(*args: str) -> str:
            raise RuntimeError("gh: Field 'stackSize' doesn't exist on type 'PullRequest'")

        self.use(broken)
        with mock.patch.object(pr_status, "STACK_FIELDS", pr_status.STACK_FIELDS):
            with self.assertRaises(RuntimeError):
                pr_status.fetch("o/r", 7)
            self.assertIn("stackEntry", pr_status.first_query())

    def test_string_variables_are_not_typed_by_gh(self) -> None:
        fake = FakeGh(self.first_read())
        self.use(fake)
        pr_status.fetch("1234/5678", 7)
        self.assertEqual(fake.calls[0]["query"][0], "--raw-field")
        self.assertEqual(fake.calls[0]["owner"], ("--raw-field", "1234"))
        self.assertEqual(fake.calls[0]["name"], ("--raw-field", "5678"))
        self.assertEqual(fake.calls[0]["number"], ("--field", "7"))


class Refs(unittest.TestCase):
    def setUp(self) -> None:
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("GH_HOST", None)

    def test_pr_references_in_every_accepted_form(self) -> None:
        self.assertEqual(pr_status.parse_ref("o/r#5", None), ("o/r", 5))
        self.assertEqual(pr_status.parse_ref("https://github.com/o/r/pull/5", None), ("o/r", 5))
        self.assertEqual(
            pr_status.parse_ref("https://github.com/o/r/pull/5/files", None), ("o/r", 5)
        )
        self.assertEqual(
            pr_status.parse_ref("https://github.com/o/r/pull/5#issuecomment-1", None), ("o/r", 5)
        )
        self.assertEqual(pr_status.parse_ref("5", "o/r"), ("o/r", 5))
        with self.assertRaises(ValueError):
            pr_status.parse_ref("5", None)
        with self.assertRaises(ValueError):
            pr_status.parse_ref("https://github.com/o/r/pull/5abc", None)

    def test_a_url_on_the_gh_host_is_accepted(self) -> None:
        self.assertEqual(pr_status.parse_ref("https://GitHub.com/o/r/pull/5", None), ("o/r", 5))
        os.environ["GH_HOST"] = "GHE.example.com"
        self.assertEqual(
            pr_status.parse_ref("https://ghe.example.com/o/r/pull/5", None), ("o/r", 5)
        )

    def test_a_url_on_a_host_gh_does_not_target_is_rejected(self) -> None:
        with self.assertRaisesRegex(ValueError, "GH_HOST"):
            pr_status.parse_ref("https://ghe.example.com/o/r/pull/5", None)
        os.environ["GH_HOST"] = "ghe.example.com"
        with self.assertRaisesRegex(ValueError, "GH_HOST"):
            pr_status.parse_ref("https://github.com/o/r/pull/5", None)

    def test_a_rest_error_keeps_the_reason_from_its_body(self) -> None:
        body = json.dumps(
            {
                "message": "Validation Failed",
                "errors": [{"message": "The listed users cannot be searched"}],
            }
        )
        failed = mock.Mock(returncode=1, stderr="gh: Validation Failed (HTTP 422)\n", stdout=body)
        with (
            mock.patch.object(subprocess, "run", return_value=failed),
            self.assertRaisesRegex(
                RuntimeError,
                r"^gh: Validation Failed \(HTTP 422\): The listed users cannot be searched$",
            ),
        ):
            pr_status.gh("api", "search/issues")
        same = mock.Mock(
            returncode=1,
            stderr="gh: Field 'x' doesn't exist\n",
            stdout=json.dumps({"errors": [{"message": "Field 'x' doesn't exist"}]}),
        )
        with (
            mock.patch.object(subprocess, "run", return_value=same),
            self.assertRaisesRegex(RuntimeError, r"^gh: Field 'x' doesn't exist$"),
        ):
            pr_status.gh("api", "graphql")

    def test_an_error_without_reasons_in_its_body_is_reported_as_gh_printed_it(self) -> None:
        for stdout in (
            "",
            '{"message": "Not Found"}',
            "not json",
            '{"errors": null}',
            '{"errors": [{"message": null}]}',
        ):
            failed = mock.Mock(returncode=1, stderr="gh: Not Found (HTTP 404)\n", stdout=stdout)
            with (
                mock.patch.object(subprocess, "run", return_value=failed),
                self.assertRaisesRegex(RuntimeError, r"^gh: Not Found \(HTTP 404\)$"),
            ):
                pr_status.gh("api", "orgs/o/teams/t/members")

    def test_a_gh_that_cannot_be_run_ends_the_run_with_one_message(self) -> None:
        for reason in (FileNotFoundError(2, "No such file"), PermissionError(13, "Not allowed")):
            for argv in (["o/r#1", "o/r#2"], ["--repo", "o/r"], []):
                with (
                    self.subTest(reason=reason, argv=argv),
                    mock.patch.object(subprocess, "run", side_effect=reason),
                    mock.patch.object(sys, "argv", ["pr_status.py", *argv]),
                    self.assertRaises(SystemExit) as exit_,
                ):
                    pr_status.main()
                self.assertEqual(
                    exit_.exception.code,
                    f"pr_status.py: error: cannot run gh, the GitHub CLI: {reason}",
                )

    def test_gh_is_pinned_to_the_host_urls_are_checked_against(self) -> None:
        with mock.patch.object(
            subprocess, "run", return_value=mock.Mock(returncode=0, stdout="")
        ) as run:
            pr_status.gh("api", "user")
            self.assertEqual(run.call_args.kwargs["env"]["GH_HOST"], "github.com")
            os.environ["GH_HOST"] = "ghe.example.com"
            pr_status.gh("api", "user")
            self.assertEqual(run.call_args.kwargs["env"]["GH_HOST"], "ghe.example.com")

    def test_an_unparsable_reference_is_a_usage_error(self) -> None:
        for argv in (["not-a-ref"], ["o/r#1", "--exclude", "not-a-ref"]):
            with (
                mock.patch.object(sys, "argv", ["pr_status.py", *argv]),
                mock.patch.object(sys, "stderr", io.StringIO()) as err,
                self.assertRaises(SystemExit) as exit_,
            ):
                pr_status.main()
            self.assertEqual(exit_.exception.code, 2)
            self.assertIn("cannot parse PR reference: not-a-ref", err.getvalue())


if __name__ == "__main__":
    unittest.main()
