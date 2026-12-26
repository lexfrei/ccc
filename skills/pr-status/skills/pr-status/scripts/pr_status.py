#!/usr/bin/env python3
"""Status table of open pull requests: unanswered review items, CI, conflicts, waiting time."""

from __future__ import annotations

import argparse
import contextlib
import datetime
import functools
import json
import operator
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from typing import Any, Final, Literal, TypedDict, TypeVar, final

# "Actionable comments posted: N" counts inline threads, not findings left in the body
CODERABBIT_SECTIONS: Final[re.Pattern[str]] = re.compile(
    r"Actionable comments(?! posted)|Outside diff|Nitpick"
)
CODERABBIT_SECTION_COUNT: Final[re.Pattern[str]] = re.compile(
    r"(?:Outside diff range comments|Nitpick comments)\s*\((\d+)\)"
)
CODERABBIT_OWN_THREAD: Final[tuple[str, ...]] = ("#discussion_r", "actionable-inline:")
CODERABBIT_LAYOUT_V1: Final[str] = "actionable-findings-layout:v1"
CODERABBIT_FINDING: Final[str] = "<!-- cr-comment:v1:"
CODERABBIT_OVERFLOW: Final[str] = "<!-- coderabbit-collapsed-overflow:v1:"
# classic headings only, with no markup in the summary: mostly confirmations and repeats, so the
# occasional downgraded finding inside goes uncounted
CODERABBIT_NOT_FINDINGS: Final[re.Pattern[str]] = re.compile(
    r"<summary>[^<]*(?:Additional|Duplicate) comments \(\d+\)</summary>"
)
BLOCKQUOTE: Final[re.Pattern[str]] = re.compile(r"<(/?)blockquote>")
CODERABBIT_ROW: Final[str] = "<!-- actionable-architecture-row:start"
CODERABBIT_ROW_END: Final[str] = "<!-- actionable-architecture-row:end -->"
# right after the row, as <em>…</em> inside a definition list or as _…_ without one
CODERABBIT_ROW_INLINE: Final[re.Pattern[str]] = re.compile(r"\s*(?:<em>|_)?Also flagged inline")
CODERABBIT_PAUSED: Final[re.Pattern[str]] = re.compile(
    r"paused (automatic|auto)[ -]?reviews", re.IGNORECASE
)
CODERABBIT_RESUME: Final[str] = "@coderabbitai resume"
FAILING: Final[frozenset[str]] = frozenset(
    {"FAILURE", "TIMED_OUT", "STARTUP_FAILURE", "ACTION_REQUIRED", "CANCELLED", "STALE", "ERROR"}
)

ReviewState = Literal["n/a", "ok", "not ok", "comment"]
REVIEW_EMOJI: Final[dict[ReviewState, str]] = {
    "n/a": "\N{HEAVY MINUS SIGN}",
    "ok": "✅",
    "not ok": "❌",
    "comment": "💬",
}
# GitHub's review decision that agrees with each state; any other decision goes to Notes
IMPLIED_DECISION: Final[dict[ReviewState, str]] = {
    "ok": "APPROVED",
    "not ok": "CHANGES_REQUESTED",
    "comment": "REVIEW_REQUIRED",
    "n/a": "REVIEW_REQUIRED",
}

PAGE_SIZE: Final[int] = 100
DISCOVERY_LIMIT: Final[int] = 300
MAX_PAGES: Final[int] = 100
PR_FIELDS: Final[str] = (
    "number title url isDraft state createdAt baseRefName headRefOid"
    " mergeable mergeStateStatus reviewDecision"
    " author { login __typename } repository { defaultBranchRef { name } }"
    # only the first 10 open PRs from the base branch, those into other repositories too;
    # page if they crowd it
    " baseRef { associatedPullRequests(states: OPEN, first: 10)"
    " { nodes { number isCrossRepository } } }"
)
# cleared for the rest of the run by the first server that predates stacked pull requests
STACK_FIELDS: str = " stack { number size } stackEntry { position }"
NO_STACK_FIELD: Final[re.Pattern[str]] = re.compile(
    r"Field 'stack(?:Entry)?' doesn't exist on type 'PullRequest'"
)
PR_CONNECTIONS: Final[dict[str, str]] = {
    "reviewRequests": (
        "requestedReviewer { __typename ... on User { login } ... on Bot { login }"
        " ... on Mannequin { login } ... on Team { slug } }"
    ),
    "reviewThreads": (
        "isResolved comments(last: 1) { nodes { author { login __typename } createdAt } }"
    ),
    "reviews": "author { login __typename } state submittedAt body commit { oid }",
    "comments": "author { login __typename } createdAt body",
}
CHECK_FIELDS: Final[str] = (
    "__typename ... on CheckRun { name conclusion status startedAt"
    " checkSuite { workflowRun { event workflow { name } } } }"
    " ... on StatusContext { context state createdAt }"
)


# What gh returns, typed by what the script gets by with rather than by what GitHub promises:
# `| None` marks a null and `total=False` a missing key that a run can finish with in at least one
# output format. The script may still fail on one of them where it does need the value.
Actor = TypedDict("Actor", {"login": "str | None", "__typename": "str | None"}, total=False)
Reviewer = TypedDict(
    "Reviewer",
    {"login": "str | None", "slug": "str | None", "__typename": "str | None"},
    total=False,
)


class _PageInfoCore(TypedDict):
    hasNextPage: bool | None


class PageInfo(_PageInfoCore, total=False):
    endCursor: str | None


class ReviewRequest(TypedDict, total=False):
    requestedReviewer: Reviewer | None


class ReviewRequests(TypedDict):
    pageInfo: PageInfo
    nodes: list[ReviewRequest]


class ThreadComment(TypedDict, total=False):
    author: Actor | None
    createdAt: str | None


class ThreadComments(TypedDict):
    nodes: list[ThreadComment | None] | None


class ReviewThread(TypedDict):
    isResolved: bool | None
    comments: ThreadComments


class ReviewThreads(TypedDict):
    pageInfo: PageInfo
    nodes: list[ReviewThread]


class ReviewedCommit(TypedDict, total=False):
    oid: str | None


class _ReviewCore(TypedDict):
    author: Actor | None


class Review(_ReviewCore, total=False):
    state: str | None
    submittedAt: str | None
    body: str | None
    commit: ReviewedCommit | None


class Reviews(TypedDict):
    pageInfo: PageInfo
    nodes: list[Review]


class _IssueCommentCore(TypedDict):
    author: Actor | None
    body: str | None


class IssueComment(_IssueCommentCore, total=False):
    createdAt: str | None


class IssueComments(TypedDict):
    pageInfo: PageInfo
    nodes: list[IssueComment]


class Workflow(TypedDict, total=False):
    name: str | None


class WorkflowRun(TypedDict, total=False):
    event: str | None
    workflow: Workflow | None


class CheckSuite(TypedDict, total=False):
    workflowRun: WorkflowRun | None


_CheckRunCore = TypedDict(
    "_CheckRunCore",
    {"__typename": Literal["CheckRun"], "name": "str | None", "status": "str | None"},
)


class CheckRun(_CheckRunCore, total=False):
    conclusion: str | None
    startedAt: str | None
    checkSuite: CheckSuite | None


# anything that does not say it is a CheckRun is read as a commit status
_StatusContextCore = TypedDict(
    "_StatusContextCore",
    {
        "__typename": "Literal['StatusContext'] | None",
        "context": "str | None",
        "state": "str | None",
    },
)


class StatusContext(_StatusContextCore, total=False):
    createdAt: str | None


class _ChecksCore(TypedDict):
    pageInfo: PageInfo


class Checks(_ChecksCore, total=False):
    nodes: list[CheckRun | StatusContext] | None


class CheckRollup(TypedDict, total=False):
    contexts: Checks | None


class HeadCommit(TypedDict):
    statusCheckRollup: CheckRollup | None


class CommitNode(TypedDict):
    commit: HeadCommit


class Commits(TypedDict):
    nodes: list[CommitNode] | None


class DefaultBranch(TypedDict, total=False):
    name: str | None


class PullRequestRepository(TypedDict, total=False):
    defaultBranchRef: DefaultBranch | None


class BranchPullRequest(TypedDict, total=False):
    number: int | None
    isCrossRepository: bool | None


class BranchPullRequests(TypedDict, total=False):
    nodes: list[BranchPullRequest | None] | None


class BaseRef(TypedDict, total=False):
    associatedPullRequests: BranchPullRequests | None


class Stack(TypedDict, total=False):
    number: int | None
    size: int | None


class StackEntry(TypedDict, total=False):
    position: int | None


class _PullRequestCore(TypedDict):
    number: int | None
    title: str | None
    url: str | None
    isDraft: bool | None
    state: str | None
    baseRefName: str | None
    headRefOid: str
    mergeable: str | None
    mergeStateStatus: str | None
    reviewDecision: str | None
    author: Actor | None
    reviewRequests: ReviewRequests
    reviewThreads: ReviewThreads
    reviews: Reviews
    comments: IssueComments
    commits: Commits


class PullRequest(_PullRequestCore, total=False):
    createdAt: str | None
    repository: PullRequestRepository | None
    baseRef: BaseRef | None
    stack: Stack | None
    stackEntry: StackEntry | None
    # not from gh: what `fetch` had to stop reading before its last page
    incomplete: list[str]


class FirstRead(TypedDict):
    pullRequest: PullRequest


class ConnectionPage(TypedDict, total=False):
    """A later page: the one connection its query names."""

    reviewRequests: ReviewRequests
    reviewThreads: ReviewThreads
    reviews: Reviews
    comments: IssueComments


class ConnectionRead(TypedDict):
    pullRequest: ConnectionPage


class PinnedRollup(TypedDict):
    contexts: Checks


class PinnedCommit(TypedDict):
    statusCheckRollup: PinnedRollup


class ChecksRead(TypedDict):
    object: PinnedCommit


class SearchPage(TypedDict):
    total_count: int
    incomplete_results: bool
    prs: list[tuple[str, int]]


class _SummaryCore(TypedDict):
    number: int | None
    title: str | None
    url: str | None
    draft: bool | None
    state: str | None
    head: str
    decision: str | None
    open_threads: int
    bot_findings: int
    human_review_bodies: int
    open_comments: int
    changes_requested: list[str]
    bot_paused: bool
    waiting_days: int
    waiting_since: Literal["review", "opened"]
    since: str
    author: str
    approval: Literal["head", "stale"] | None
    review: ReviewState
    conflict: bool | None
    ci_failing: list[str | None]
    ci_pending: list[str | None]
    ci_total: int
    base: str | None
    stacked_on: str | None
    parent: int | None
    stack: int | None
    stack_position: int | None
    stack_size: int | None
    requested: list[str]


@final
class Summary(_SummaryCore, total=False):
    """One table row; `--format json` prints its keys in this order.

    `incomplete` is there only when something could not be read to its last page.
    """

    incomplete: list[str]


@final
class ErrorRow(TypedDict):
    """A PR that could not be read."""

    number: int
    error: str


class Arguments(argparse.Namespace):
    prs: list[str]
    repo: list[str]
    org: list[str]
    author: str | None
    search: str | None
    exclude_team: list[str]
    include_drafts: bool
    exclude: list[str]
    format: Literal["markdown", "json"]


Kind = TypeVar("Kind")
Shape = TypeVar("Shape")
Given = TypeVar("Given")
Connection = TypeVar("Connection", ReviewRequests, ReviewThreads, Reviews, IssueComments, Checks)


class BrokenResponse(ValueError):
    """What gh printed does not have the shape the script asked for."""


class Json:
    """A value from gh and the path to it. Reading it as a type checks that type."""

    def __init__(self, value: object, path: str = "") -> None:
        self._value = value
        self._path = path

    def broken(self, expected: str) -> BrokenResponse:
        found = "null or missing" if self._value is None else json.dumps(self._value)[:40]
        field = f"{self._path} is " if self._path else ""
        return BrokenResponse(f"bad answer from gh: {field}{found}, not {expected}")

    def _read(self, kind: type[Kind], expected: str) -> Kind:
        # bool is a subclass of int, and JSON keeps the two apart
        if isinstance(self._value, kind) and (kind is bool or not isinstance(self._value, bool)):
            return self._value
        raise self.broken(expected)

    def __getitem__(self, key: str) -> Json:
        """The value under `key`; a missing key reads as null."""
        path = f"{self._path}.{key}" if self._path else key
        return Json(self._read(dict, "an object").get(key), path)

    def text(self) -> str:
        return self._read(str, "text")

    def number(self) -> int:
        return self._read(int, "a whole number")

    def flag(self) -> bool:
        return self._read(bool, "true or false")

    def items(self) -> list[Json]:
        values = self._read(list, "a list")
        return [Json(value, f"{self._path}[{i}]") for i, value in enumerate(values)]

    def maybe(self, read: Callable[[Json], Shape]) -> Shape | None:
        """`read` of this value, or None for a null."""
        return None if self._value is None else read(self)


def _decode(text: str, shape: type[Shape], *path: str) -> Shape:
    """The JSON gh printed, or the part of it under `path`, as `shape`."""
    data: Any = _load(text)
    for key in path:
        data = data[key]
    # checked here: it is JSON and `path` exists. Not checked: `shape`; a field is checked where it
    # is read, so one this run does not need cannot cost a row
    typed: Shape = data
    return typed


def _given(value: Given | None, error: Exception) -> Given:
    """`value`, or `error` where the script cannot go on with a null."""
    if value is None:
        raise error
    return value


def _no_attribute(name: str) -> AttributeError:
    return AttributeError(f"'NoneType' object has no attribute '{name}'")


def _load(text: str) -> object:
    try:
        value: object = json.loads(text)
    except ValueError as e:
        raise BrokenResponse(f"bad answer from gh: not JSON: {e}") from None
    return value


def _answer(text: str) -> Json:
    return Json(_load(text))


def _found_pr(item: Json) -> tuple[str, int]:
    url = item["repository_url"]
    _, found, repo = url.text().partition("/repos/")
    if not found:
        raise url.broken("the address of a repository")
    return repo, item["number"].number()


def _search_page(page: Json) -> SearchPage:
    return {
        "total_count": page["total_count"].number(),
        "incomplete_results": page["incomplete_results"].maybe(Json.flag) or False,
        "prs": [_found_pr(item) for item in page["items"].items()],
    }


def _page(name: str, fields: str, after: bool = False) -> str:
    cursor = ", after: $after" if after else ""
    return (
        f"{name}(first: {PAGE_SIZE}{cursor})"
        f" {{ pageInfo {{ hasNextPage endCursor }} nodes {{ {fields} }} }}"
    )


def _query(variables: str, selection: str) -> str:
    return f"query({variables}) {{ repository(owner: $owner, name: $name) {{ {selection} }} }}"


def first_query() -> str:
    connections = " ".join(_page(n, f) for n, f in PR_CONNECTIONS.items())
    rollup = f"statusCheckRollup {{ {_page('contexts', CHECK_FIELDS)} }}"
    return _query(
        "$owner: String!, $name: String!, $number: Int!",
        f"pullRequest(number: $number) {{ {PR_FIELDS}{STACK_FIELDS} {connections}"
        f" commits(last: 1) {{ nodes {{ commit {{ {rollup} }} }} }} }}",
    )


def pr_page_query(name: str) -> str:
    return _query(
        "$owner: String!, $name: String!, $number: Int!, $after: String!",
        f"pullRequest(number: $number) {{ {_page(name, PR_CONNECTIONS[name], after=True)} }}",
    )


def checks_page_query() -> str:
    # pinned to the head read first: a push between pages must not splice two commits' checks
    return _query(
        "$owner: String!, $name: String!, $head: GitObjectID!, $after: String!",
        "object(oid: $head) { ... on Commit { statusCheckRollup {"
        f" {_page('contexts', CHECK_FIELDS, after=True)} }} }} }}",
    )


def _login(actor: Actor | None) -> str:
    return (actor or {}).get("login") or "ghost"


def _is_bot(actor: Actor | None) -> bool:
    return (actor or {}).get("__typename") == "Bot" or _login(actor).endswith("[bot]")


def _ts(s: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))


def _comparable(a: str | None, b: str | None, sign: str) -> tuple[str, str]:
    """Both, unless one is null: that raises here, so a null that is never compared passes."""
    if a is None or b is None:
        kinds = f"'{type(a).__name__}' and '{type(b).__name__}'"
        raise TypeError(f"'{sign}' not supported between instances of {kinds}")
    return a, b


def _newer(at: str | None, than: str | None) -> bool:
    left, right = _comparable(at, than, ">")
    return left > right


def _newest(times: Iterable[str | None]) -> str | None:
    """`max` of the times, "" for none."""
    remaining = iter(times)
    newest = next(remaining, "")
    for at in remaining:
        if _newer(at, newest):
            newest = at
    return newest


def _sorted_names(names: Iterable[str | None]) -> list[str | None]:
    def order(a: str | None, b: str | None) -> int:
        left, right = _comparable(a, b, "<")
        return -1 if left < right else 0

    return sorted(names, key=functools.cmp_to_key(order))


def _drop_sections(body: str, heading: re.Pattern[str]) -> str:
    """`body` without each section whose summary matches `heading`.

    A section runs up to the blockquote that closes it.
    """
    kept: list[str] = []
    pos = 0
    for m in heading.finditer(body):
        if m.start() < pos:
            continue
        kept.append(body[pos : m.start()])
        depth, pos = 0, len(body)
        for tag in BLOCKQUOTE.finditer(body, m.end()):
            depth += -1 if tag.group(1) else 1
            if depth == 0:
                pos = tag.end()
                break
    kept.append(body[pos:])
    return "".join(kept)


def body_findings(body: str | None) -> int:
    """Findings listed in a CodeRabbit review body that have no review thread of their own."""
    body = body or ""
    if CODERABBIT_LAYOUT_V1 not in body:
        body = _drop_sections(body, CODERABBIT_NOT_FINDINGS)
    if CODERABBIT_LAYOUT_V1 in body or CODERABBIT_FINDING in body or CODERABBIT_ROW in body:
        rows = body.split(CODERABBIT_ROW)[1:]
        # a row that repeats an inline comment of the same review is flagged so
        after_rows = (row.partition(CODERABBIT_ROW_END)[2] for row in rows)
        own_rows = sum(1 for after in after_rows if not CODERABBIT_ROW_INLINE.match(after))
        return body.count(CODERABBIT_FINDING) + own_rows
    if not CODERABBIT_SECTIONS.search(body):
        return 0
    items = body.split("<li>")[1:]
    if not items:
        return sum(int(n) for n in CODERABBIT_SECTION_COUNT.findall(body)) or 1
    # an item that opens with a discussion link or an inline-comment marker is already a review
    # thread
    return sum(1 for item in items if not any(m in item[:400] for m in CODERABBIT_OWN_THREAD))


def summarize(pr: PullRequest, now: datetime.datetime) -> Summary:
    me = _login(pr["author"])
    # a review that is still pending has no submission time
    reviews = [(at, r) for r in pr["reviews"]["nodes"] if (at := r.get("submittedAt"))]
    comments = pr["comments"]["nodes"]

    mine = [c["createdAt"] for c in comments if _login(c["author"]) == me]
    mine += [at for at, r in reviews if _login(r["author"]) == me]
    last_mine = _newest(mine)

    open_threads = 0
    for t in pr["reviewThreads"]["nodes"]:
        last = (t["comments"]["nodes"] or [None])[-1]
        if not t["isResolved"] and last and _login(last.get("author")) != me:
            open_threads += 1

    human = [(at, r) for at, r in reviews if not _is_bot(r["author"]) and _login(r["author"]) != me]
    latest: dict[str, Review] = {}
    for _, r in sorted(human, key=lambda submitted: submitted[0]):
        if r["state"] in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            latest[_login(r["author"])] = r
    changes_requested = sorted(a for a, r in latest.items() if r["state"] == "CHANGES_REQUESTED")
    approvals = [r for r in latest.values() if r["state"] == "APPROVED"]

    bot_findings = sum(
        body_findings(r["body"])
        for at, r in reviews
        if _is_bot(r["author"]) and _newer(at, last_mine)
    )
    # findings that do not fit a review body arrive as separate issue comments
    bot_findings += sum(
        body_findings(c["body"])
        for c in comments
        if _is_bot(c["author"])
        and CODERABBIT_OVERFLOW in (c["body"] or "")
        and _newer(c["createdAt"], last_mine)
    )
    human_review_bodies = sum(
        1
        for at, r in human
        if r["state"] == "COMMENTED" and (r["body"] or "").strip() and _newer(at, last_mine)
    )
    open_comments = sum(
        1
        for c in comments
        if not _is_bot(c["author"])
        and _login(c["author"]) != me
        and _newer(c["createdAt"], last_mine)
    )
    paused_at = _newest(
        c["createdAt"]
        for c in comments
        if _is_bot(c["author"]) and CODERABBIT_PAUSED.search(c["body"] or "")
    )
    # the pause notice quotes the resume command itself, so only a human's command counts
    resumed_at = _newest(
        c["createdAt"]
        for c in comments
        if not _is_bot(c["author"]) and CODERABBIT_RESUME in (c["body"] or "").lower()
    )

    if human:
        since = max(at for at, _ in human)
    else:
        since = _given(pr["createdAt"], _no_attribute("replace"))
    waiting_days = (now - _ts(since)).days

    approval: Literal["head", "stale"] | None = None
    if approvals:
        on_head = any((r.get("commit") or {}).get("oid") == pr["headRefOid"] for r in approvals)
        approval = "head" if on_head else "stale"
    review: ReviewState = (
        "not ok" if changes_requested else "ok" if approvals else "comment" if human else "n/a"
    )

    conflict: bool | None
    if pr["mergeable"] == "CONFLICTING" or pr["mergeStateStatus"] == "DIRTY":
        conflict = True
    elif pr["mergeable"] == "UNKNOWN":
        conflict = None
    else:
        conflict = False

    # (started, name, state) of the newest run of each check
    newest: dict[tuple[str | None, ...], tuple[str, str | None, str]] = {}
    commit_nodes = pr["commits"]["nodes"]
    rollup = commit_nodes[-1]["commit"]["statusCheckRollup"] if commit_nodes else None
    contexts = (rollup or {}).get("contexts")
    checks = contexts.get("nodes") if contexts else None
    for c in checks or []:
        if c["__typename"] == "CheckRun":
            # the same key `gh pr checks` deduplicates by: one check per name, workflow and event
            run: WorkflowRun = (c.get("checkSuite") or {}).get("workflowRun") or {}
            name, started = c["name"], c.get("startedAt") or ""
            key: tuple[str | None, ...] = (
                "check",
                name,
                (run.get("workflow") or {}).get("name"),
                run.get("event"),
            )
            state = c["conclusion"] if c["status"] == "COMPLETED" else "PENDING"
        else:
            name, started, state = c["context"], c.get("createdAt") or "", c["state"]
            key = ("status", name)
        if key not in newest or started >= newest[key][0]:
            newest[key] = (started, name, state or "PENDING")
    ci_failing = _sorted_names({n for _, n, s in newest.values() if s in FAILING})
    ci_pending = _sorted_names(n for _, n, s in newest.values() if s in ("PENDING", "EXPECTED"))

    default = ((pr.get("repository") or {}).get("defaultBranchRef") or {}).get("name")
    stacked_on = pr["baseRefName"] if default and pr["baseRefName"] != default else None
    # the parent is an open PR of this repository whose head branch is this PR's base, never one
    # from the default branch; the head ref lives here, so a PR across repositories is one into
    # another repository
    heads = ((pr.get("baseRef") or {}).get("associatedPullRequests") or {}).get("nodes") or []
    parent = None
    if stacked_on:
        unreadable = TypeError("'NoneType' object is not subscriptable")
        open_prs = (_given(h, unreadable) for h in heads)
        parent = next((h["number"] for h in open_prs if not h["isCrossRepository"]), None)
    stack: Stack = pr.get("stack") or {}
    entry: StackEntry = pr.get("stackEntry") or {}
    # a reviewer type the query does not name, such as an enterprise team, has only its __typename
    reviewers = (n.get("requestedReviewer") or {} for n in pr["reviewRequests"]["nodes"])
    names = (n.get("login") or n.get("slug") or n.get("__typename") for n in reviewers)
    requested = sorted(filter(None, names))

    summary: Summary = {
        "number": pr["number"],
        "title": pr["title"],
        "url": pr["url"],
        "draft": pr["isDraft"],
        "state": pr["state"],
        "head": pr["headRefOid"][:12],
        "decision": pr["reviewDecision"],
        "open_threads": open_threads,
        "bot_findings": bot_findings,
        "human_review_bodies": human_review_bodies,
        "open_comments": open_comments,
        "changes_requested": changes_requested,
        "bot_paused": _newer(paused_at, resumed_at),
        "waiting_days": waiting_days,
        "waiting_since": "review" if human else "opened",
        "since": since[:10],
        "author": me,
        "approval": approval,
        "review": review,
        "conflict": conflict,
        "ci_failing": ci_failing,
        "ci_pending": ci_pending,
        "ci_total": len(newest),
        "base": pr["baseRefName"],
        "stacked_on": stacked_on,
        "parent": parent,
        "stack": stack.get("number"),
        "stack_position": entry.get("position"),
        "stack_size": stack.get("size"),
        "requested": requested,
    }
    incomplete = pr.get("incomplete")
    if incomplete:
        summary["incomplete"] = incomplete
    return summary


def gh_host() -> str:
    return os.environ.get("GH_HOST") or "github.com"


def parse_ref(ref: str, default_repo: str | None) -> tuple[str, int]:
    m = re.fullmatch(r"https://([^/]+)/([^/]+/[^/]+)/pull/(\d+)(?:[/?#].*)?", ref)
    if m:
        host = gh_host()
        if m.group(1).lower() != host.lower():
            raise ValueError(
                f"{ref} is on {m.group(1)}, but gh targets {host}; set GH_HOST to the PR's host"
            )
        return m.group(2), int(m.group(3))
    m = re.fullmatch(r"([^/#\s]+/[^/#\s]+)#(\d+)", ref)
    if m:
        return m.group(1), int(m.group(2))
    if ref.isdigit():
        if not default_repo:
            raise ValueError(f"bare PR number {ref} needs exactly one --repo")
        return default_repo, int(ref)
    raise ValueError(f"cannot parse PR reference: {ref}")


def gh(*args: str) -> str:
    # pinned explicitly: unset, gh would fall back to the only host in its config, not github.com
    env = dict(os.environ, GH_HOST=gh_host())
    try:
        r = subprocess.run(["gh", *args], capture_output=True, text=True, env=env)
    except OSError as e:
        # no other call can do better, so the run ends here instead of in one error row per PR
        sys.exit(f"pr_status.py: error: cannot run gh, the GitHub CLI: {e}")
    if r.returncode != 0:
        detail = r.stderr.strip() or f"gh {' '.join(args)} failed"
        with contextlib.suppress(ValueError):
            # a REST error keeps its reason in the JSON body, not on stderr
            reasons = [e["message"].text() for e in _answer(r.stdout)["errors"].items()]
            detail += "".join(f": {reason}" for reason in reasons if reason not in detail)
        raise RuntimeError(detail)
    return r.stdout


def team_members(team: str) -> list[str]:
    org, slug = team.split("/", 1)
    try:
        logins = gh("api", "--paginate", f"orgs/{org}/teams/{slug}/members", "--jq", ".[].login")
    except RuntimeError as e:
        raise RuntimeError(f"--exclude-team {team}: {e}") from None
    return logins.split()


def grouped(query: str) -> str:
    """`query` in parentheses when it has operators or parentheses of its own.

    AND would otherwise split it. Only then: a server without GitHub's advanced issue search reads
    parentheses as words and finds nothing.
    """
    operators = re.search(r"(?:^|\s)(?:OR|AND|NOT)(?:\s|$)|\(", query)
    return f"( {query} )" if operators else query


def search_page(q: str, page: int) -> SearchPage:
    # the REST search allows 30 calls a minute per user, shared with every other client of that user
    waits = [60, 60]
    while True:
        try:
            answer = gh(
                "api",
                "--method",
                "GET",
                "search/issues",
                "--raw-field",
                f"q={q}",
                "--raw-field",
                "advanced_search=true",
                "--raw-field",
                "sort=created",
                "--raw-field",
                f"per_page={PAGE_SIZE}",
                "--raw-field",
                f"page={page}",
            )
        except RuntimeError as e:
            if not waits or "rate limit" not in str(e).lower():
                raise
            wait = waits.pop()
            print(
                f"warning: GitHub's search rate limit is spent; retrying in {wait}s",
                file=sys.stderr,
            )
            time.sleep(wait)
        else:
            return _search_page(_answer(answer))


def discover(scopes: list[str], query: str, drafts: bool) -> list[tuple[str, int]]:
    """Open PRs matching `query`, GitHub search syntax, in each scope, the newest first.

    A scope is `repo:O/R` or `user:O`.
    """
    found: list[tuple[str, int]] = []
    for scope in scopes:
        # the REST search takes the query word for word; gh search prs would quote words again,
        # gh pr list rank them
        terms = [grouped(query), scope, "is:pr is:open", "" if drafts else "draft:false"]
        q = " ".join(filter(None, terms))
        prs: list[tuple[str, int]] = []
        incomplete = False
        while True:
            page = search_page(q, len(prs) // PAGE_SIZE + 1)
            prs += page["prs"]
            incomplete = incomplete or page["incomplete_results"]
            if len(page["prs"]) < PAGE_SIZE or len(prs) >= DISCOVERY_LIMIT:
                break
        if incomplete:
            print(
                f"warning: the search for {scope} timed out; GitHub returned only part of it",
                file=sys.stderr,
            )
        if page["total_count"] > len(prs):
            print(
                f"warning: {page['total_count']} open PRs match {scope};"
                f" only the newest {len(prs)} are listed",
                file=sys.stderr,
            )
        found += prs
    return found


def graphql(query: str, shape: type[Shape], **variables: str | int | None) -> Shape:
    args = ["api", "graphql", "--raw-field", f"query={query}"]
    for key, value in variables.items():
        # --field would turn a numeric-looking owner or repository name into an Int
        args += ["--field" if isinstance(value, int) else "--raw-field", f"{key}={value}"]
    return _decode(gh(*args), shape, "data", "repository")


def _drain(connection: Connection | None, next_page: Callable[[str | None], Connection]) -> bool:
    """Append the later pages to `connection`. False when it had to stop before the last one."""
    seen: set[str | None] = {None}
    while connection and connection["pageInfo"]["hasNextPage"]:
        cursor = connection["pageInfo"]["endCursor"]
        # a cursor that came before would be answered with the same page for ever
        if cursor in seen or len(seen) == MAX_PAGES:
            return False
        seen.add(cursor)
        page = next_page(cursor)
        nodes = connection["nodes"]
        # `nodes += page["nodes"]`, spelled so that either may be null, which raises
        connection["nodes"] = functools.reduce(operator.iadd, [page["nodes"]], nodes)
        connection["pageInfo"] = page["pageInfo"]
    return True


def fetch(repo: str, number: int) -> PullRequest:
    global STACK_FIELDS
    owner, name = repo.split("/", 1)
    try:
        pr = graphql(first_query(), FirstRead, owner=owner, name=name, number=number)["pullRequest"]
    except RuntimeError as e:
        if not (STACK_FIELDS and NO_STACK_FIELD.search(str(e))):
            raise
        STACK_FIELDS = ""
        pr = graphql(first_query(), FirstRead, owner=owner, name=name, number=number)["pullRequest"]

    def later(connection: str, after: str | None) -> ConnectionPage:
        query = pr_page_query(connection)
        page = graphql(query, ConnectionRead, owner=owner, name=name, number=number, after=after)
        return page["pullRequest"]

    whole = {
        "requested reviewers": _drain(
            pr["reviewRequests"], lambda after: later("reviewRequests", after)["reviewRequests"]
        ),
        "review threads": _drain(
            pr["reviewThreads"], lambda after: later("reviewThreads", after)["reviewThreads"]
        ),
        "reviews": _drain(pr["reviews"], lambda after: later("reviews", after)["reviews"]),
        "comments": _drain(pr["comments"], lambda after: later("comments", after)["comments"]),
    }
    commits = pr["commits"]["nodes"]
    rollup = commits[-1]["commit"]["statusCheckRollup"] if commits else None
    whole["checks"] = _drain(
        (rollup or {}).get("contexts"),
        lambda after: graphql(
            checks_page_query(),
            ChecksRead,
            owner=owner,
            name=name,
            head=pr["headRefOid"],
            after=after,
        )["object"]["statusCheckRollup"]["contexts"],
    )
    pr["incomplete"] = [name for name, read in whole.items() if not read]
    return pr


def cell_unanswered(s: Summary) -> str:
    parts = []
    if s["changes_requested"]:
        parts.append("changes requested: " + ", ".join(s["changes_requested"]))
    if s["open_threads"]:
        parts.append(f"threads: {s['open_threads']}")
    if s["bot_findings"]:
        parts.append(f"bot findings outside threads: {s['bot_findings']}")
    if s["human_review_bodies"]:
        parts.append(f"review comments: {s['human_review_bodies']}")
    if s["open_comments"]:
        parts.append(f"comments: {s['open_comments']}")
    return "; ".join(parts) or "—"


def cell_ci(s: Summary) -> str:
    if s["ci_failing"]:
        unnamed = TypeError("sequence item 0: expected str instance, NoneType found")
        return "🔴 " + ", ".join(_given(name, unnamed) for name in s["ci_failing"])
    if s["ci_pending"]:
        return f"🟡 pending {len(s['ci_pending'])}"
    return "🟢" if s["ci_total"] else "—"


def cell_review(s: Summary) -> str:
    # a plain check without an emoji form: one cell wide, drawn in the text colour
    stale = s["review"] == "ok" and s["approval"] == "stale"
    return "✓" if stale else REVIEW_EMOJI[s["review"]]


def in_stack(s: Summary) -> bool:
    return bool(s["stack"] or s["parent"])


def cell_stack(
    repo: str, s: Summary, listed: dict[tuple[str, int | None], Summary], below: bool = False
) -> str:
    """`below`: a listed PR sits on this one, which makes it the bottom of a manual stack."""
    if not (in_stack(s) or below):
        return "—"
    (_, kind, number), _ = _stack_group(repo, s, listed)
    # built from the PR's own URL, so the link stays on the server and repository name the PR came
    # from
    server_repo = _given(s["url"], _no_attribute("rsplit")).rsplit("/pull/", 1)[0]
    # a native stack number is not a PR, so only a manual stack's PR gets the `#`
    if kind == "stack":
        return f"[{number}]({server_repo}/stack/{number})"
    return f"[#{number}]({server_repo}/pull/{number})"


def cell_notes(s: Summary) -> str:
    notes = []
    if s["state"] != "OPEN":
        notes.append(_given(s["state"], _no_attribute("lower")).lower())
    if s["draft"]:
        notes.append("draft")
    if s["decision"] and s["decision"] != IMPLIED_DECISION[s["review"]]:
        notes.append(s["decision"])
    if s["stacked_on"] and not s["parent"]:
        notes.append(f"base {s['stacked_on']}")
    if s["requested"]:
        shown = s["requested"][:3]
        more = len(s["requested"]) - len(shown)
        notes.append("requested: " + ", ".join(shown) + (f" +{more}" if more else ""))
    if s["bot_paused"]:
        notes.append("bot reviews paused")
    if "incomplete" in s:
        notes.append("not read to the end: " + ", ".join(s["incomplete"]))
    return "; ".join(notes) or "—"


def _row(*cells: str | None) -> str:
    texts = (_given(c, _no_attribute("replace")) for c in cells)
    return "| " + " | ".join(text.replace("|", "\\|") for text in texts) + " |"


def _parent_key(repo: str, s: Summary) -> tuple[str, int | None]:
    return repo.lower(), s["parent"]


def _listed(rows: list[tuple[str, Summary | ErrorRow]]) -> dict[tuple[str, int | None], Summary]:
    return {(repo.lower(), s["number"]): s for repo, s in rows if "error" not in s}


def _stack_group(
    repo: str, s: Summary, listed: dict[tuple[str, int | None], Summary]
) -> tuple[tuple[str, str, int | None], int]:
    """The stack a row belongs to and its height in it from the trunk up.

    Found by walking down through listed rows.
    """
    chain = [s]
    while not chain[-1]["stack"]:
        below = listed.get(_parent_key(repo, chain[-1]))
        if below is None or any(below is c for c in chain):
            break
        chain.append(below)
    bottom = chain[-1]
    if bottom["stack"]:
        unplaced = TypeError("unsupported operand type(s) for +: 'NoneType' and 'int'")
        position = _given(bottom["stack_position"], unplaced)
        return (repo.lower(), "stack", bottom["stack"]), position + len(chain) - 1
    # a parent left at the bottom of the walk is an open PR outside the table: the stack is named
    # after it
    return (repo.lower(), "pr", bottom["parent"] or bottom["number"]), len(chain) - 1


def stack_order(rows: list[tuple[str, Summary | ErrorRow]]) -> list[tuple[str, Summary | ErrorRow]]:
    """`rows` with each stack kept together where its first row stands, from the trunk up."""
    listed = _listed(rows)
    groups: dict[int | tuple[str, str, int | None], list[tuple[int, str, Summary | ErrorRow]]] = {}
    for i, (repo, s) in enumerate(rows):
        key, height = (i, 0) if "error" in s else _stack_group(repo, s, listed)
        groups.setdefault(key, []).append((height, repo, s))
    return [
        (repo, s)
        for members in groups.values()
        for _, repo, s in sorted(members, key=lambda m: m[0])
    ]


def render(rows: list[tuple[str, Summary | ErrorRow]]) -> str:
    parents = {_parent_key(repo, s) for repo, s in rows if "error" not in s}
    listed = _listed(rows)
    stacked = any(in_stack(s) for _, s in rows if "error" not in s)
    several = len({s["author"] for _, s in rows if "error" not in s}) > 1
    header = [
        "PR",
        "Title",
        *(["Author"] if several else []),
        *(["Stack"] if stacked else []),
        "Waiting",
        "Rev",
        "CI",
        "Conflict",
        "Unanswered",
        "Notes",
    ]
    lines = [_row(*header), _row(*["---"] * len(header))]
    for repo, s in rows:
        if "error" in s:
            blank = [""] * (len(header) - 2)
            lines.append(_row(f"{repo}#{s['number']}", f"error: {s['error']}", *blank))
            continue
        waiting = f"{s['waiting_days']}d since {s['waiting_since']} {s['since']}"
        conflict = "—"
        if s["state"] == "OPEN":
            conflict = {True: "yes", False: "no", None: "unknown"}[s["conflict"]]
        below = (repo.lower(), s["number"]) in parents
        stack = [cell_stack(repo, s, listed, below)] if stacked else []
        author = [s["author"]] if several else []
        lines.append(
            _row(
                f"[{repo}#{s['number']}]({s['url']})",
                s["title"],
                *author,
                *stack,
                waiting,
                cell_review(s),
                cell_ci(s),
                conflict,
                cell_unanswered(s),
                cell_notes(s),
            )
        )
    return "\n".join(lines)


def problem(e: Exception) -> str:
    """One line that says what went wrong with a PR."""
    if isinstance(e, KeyError):
        text = f"bad answer from gh: {e} is missing"
    elif isinstance(e, (RuntimeError, ValueError)):
        text = str(e)
    else:
        text = f"cannot read this PR: {type(e).__name__}: {e}"
    return text.splitlines()[0][:120]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("prs", nargs="*", help="PR refs: owner/repo#N, URL, or N with a single --repo")
    ap.add_argument("--repo", action="append", default=[], help="owner/repo to scan (repeatable)")
    ap.add_argument(
        "--org", action="append", default=[], help="owner whose repos to scan (repeatable)"
    )
    ap.add_argument(
        "--author", help="PR author to scan for, short for --search author:LOGIN; default @me"
    )
    ap.add_argument(
        "--search",
        help="GitHub search qualifiers for --repo/--org scans; replaces the default author",
    )
    ap.add_argument(
        "--exclude-team",
        action="append",
        default=[],
        metavar="ORG/TEAM",
        help="drop PRs by the team's members from scans (repeatable)",
    )
    ap.add_argument(
        "--include-drafts", action="store_true", help="include drafts found by --repo/--org"
    )
    ap.add_argument("--exclude", action="append", default=[], help="PR refs to drop (repeatable)")
    ap.add_argument("--format", choices=("markdown", "json"), default="markdown")
    a = ap.parse_args(namespace=Arguments())

    single = a.repo[0] if len(a.repo) == 1 else None
    try:
        targets = [parse_ref(r, single) for r in a.prs]
        drop = {(r.lower(), n) for r, n in (parse_ref(r, single) for r in a.exclude)}
    except ValueError as e:
        ap.error(str(e))
    for team in a.exclude_team:
        if not re.fullmatch(r"[^/\s]+/[^/\s]+", team):
            ap.error(f"--exclude-team takes ORG/TEAM, not {team}")
    search = a.search.strip() if a.search is not None else "" if a.author else "author:@me"

    def query() -> str:
        terms = [f"author:{a.author}"] if a.author else []
        terms += [f"-author:{login}" for team in a.exclude_team for login in team_members(team)]
        # AND binds tighter than OR, so a search with OR joined to more terms keeps its own group
        return " ".join(filter(None, [grouped(search) if terms else search, *terms]))

    try:
        if (a.repo and not a.prs) or a.org:
            scopes = [f"repo:{r}" for r in (a.repo if not a.prs else [])]
            scopes += [f"user:{o}" for o in a.org]
            targets += discover(scopes, query(), a.include_drafts)
        if not (a.prs or a.repo or a.org):
            view = gh("repo", "view", "--json", "nameWithOwner")
            repo = _answer(view)["nameWithOwner"].text()
            targets = discover([f"repo:{repo}"], query(), a.include_drafts)
    except (RuntimeError, ValueError) as e:
        ap.exit(1, f"{ap.prog}: error: {e}\n")
    # GitHub names are case-insensitive; search returns the canonical case, --repo and --exclude
    # what was typed
    unique: dict[tuple[str, int], tuple[str, int]] = {}
    for repo, number in targets:
        unique.setdefault((repo.lower(), number), (repo, number))
    targets = sorted(t for k, t in unique.items() if k not in drop)

    now = datetime.datetime.now(datetime.timezone.utc)  # noqa: UP017 - datetime.UTC needs Python 3.11
    rows: list[tuple[str, Summary | ErrorRow]] = []
    for repo, number in targets:
        try:
            s = summarize(fetch(repo, number), now)
            if s["conflict"] is None and s["state"] == "OPEN":
                # GitHub computes mergeability on the first read; the second read usually has it
                time.sleep(3)
                s = summarize(fetch(repo, number), now)
            # a row that cannot be placed or shown on its own must not cost the others
            render(stack_order([(repo, s)]))
            rows.append((repo, s))
        except Exception as e:
            rows.append((repo, {"number": number, "error": problem(e)}))

    rows = stack_order(rows)
    if a.format == "json":
        print(json.dumps([{**s, "repo": r} for r, s in rows], ensure_ascii=False, indent=1))
    else:
        print(render(rows))
    return 1 if any("error" in s for _, s in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
