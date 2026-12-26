#!/usr/bin/env python3
"""Status table of open pull requests: unanswered review items, CI, conflicts, waiting time."""

from __future__ import annotations

import argparse
import contextlib
import datetime
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final, Literal, TypedDict, TypeVar, final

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
# enough comments from the end of a thread to find the last submitted one behind unsent replies
THREAD_TAIL: Final[int] = 10
PR_CONNECTIONS: Final[dict[str, str]] = {
    "reviewRequests": (
        "requestedReviewer { __typename ... on User { login } ... on Bot { login }"
        " ... on Mannequin { login } ... on Team { slug } }"
    ),
    "reviewThreads": (
        f"isResolved comments(last: {THREAD_TAIL}) {{ nodes {{"
        " author { login __typename } createdAt state } }"
    ),
    "reviews": "author { login __typename } state submittedAt body commit { oid }",
    "comments": "author { login __typename } createdAt body",
}
CHECK_FIELDS: Final[str] = (
    "__typename ... on CheckRun { name conclusion status startedAt"
    " checkSuite { workflowRun { event workflow { name } } } }"
    " ... on StatusContext { context state createdAt }"
)


@dataclass(frozen=True)
class Actor:
    login: str
    is_bot: bool


# GitHub returns no author once the account is deleted, and shows this login in its place
GHOST: Final[Actor] = Actor("ghost", is_bot=False)


@dataclass(frozen=True)
class Review:
    author: Actor
    state: str
    # None while the review is a draft only its author can see
    submitted_at: str | None
    body: str
    commit: str | None


@dataclass(frozen=True)
class Comment:
    author: Actor
    created_at: str
    body: str


@dataclass(frozen=True)
class Thread:
    resolved: bool
    last_author: Actor | None


@dataclass(frozen=True)
class Check:
    # what `gh pr checks` deduplicates by: name, workflow and event for a check run
    key: tuple[str | None, ...]
    name: str
    started_at: str
    state: str


@dataclass(frozen=True)
class Stack:
    number: int
    size: int
    position: int


@dataclass(frozen=True)
class PullRequest:
    number: int
    title: str
    url: str
    draft: bool
    state: str
    created_at: str
    base: str
    head: str
    mergeable: str
    merge_state: str
    decision: str | None
    author: Actor
    default_branch: str | None
    # open PRs of this repository whose head branch is this PR's base
    below: list[int]
    stack: Stack | None
    requested: list[str]
    threads: list[Thread]
    reviews: list[Review]
    comments: list[Comment]
    checks: list[Check]
    # what had to be left before its last page
    incomplete: list[str]


class SearchPage(TypedDict):
    total_count: int
    incomplete_results: bool
    prs: list[tuple[str, int]]


class _SummaryCore(TypedDict):
    number: int
    title: str
    url: str
    draft: bool
    state: str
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
    ci_failing: list[str]
    ci_pending: list[str]
    ci_total: int
    base: str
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


MISSING: Final[object] = object()


class BrokenResponse(ValueError):
    """What gh printed does not have the shape the script asked for."""


class Json:
    """A value from gh and the path to it. Reading it as a type checks that type."""

    def __init__(self, value: object, path: str = "") -> None:
        self._value = value
        self._path = path

    def broken(self, expected: str) -> BrokenResponse:
        found = "missing" if self._value is MISSING else json.dumps(self._value)[:40]
        field = f"{self._path} is " if self._path else ""
        return BrokenResponse(f"bad answer from gh: {field}{found}, not {expected}")

    def _read(self, kind: type[Kind], expected: str) -> Kind:
        # bool is a subclass of int, and JSON keeps the two apart
        if isinstance(self._value, kind) and (kind is bool or not isinstance(self._value, bool)):
            return self._value
        raise self.broken(expected)

    def __getitem__(self, key: str) -> Json:
        path = f"{self._path}.{key}" if self._path else key
        return Json(self._read(dict, "an object").get(key, MISSING), path)

    def get(self, key: str) -> Json:
        """The value under a key that may be absent, which then reads as null."""
        value = self[key]
        return Json(None, value._path) if value._value is MISSING else value

    def text(self) -> str:
        return self._read(str, "text")

    def number(self) -> int:
        return self._read(int, "a whole number")

    def flag(self) -> bool:
        return self._read(bool, "true or false")

    def items(self) -> list[Json]:
        values = self._read(list, "a list")
        return [Json(value, f"{self._path}[{i}]") for i, value in enumerate(values)]

    def time(self) -> str:
        """Kept as gh printed it: these times are in one format and sort as text."""
        text = self.text()
        try:
            _ts(text)
        except ValueError:
            raise self.broken("a time") from None
        return text

    def as_root(self) -> Json:
        """This object, with the paths inside it starting here."""
        self._read(dict, "an object")
        return Json(self._value)

    def maybe(self, read: Callable[[Json], Shape]) -> Shape | None:
        """`read` of this value, or None for a null."""
        return None if self._value is None else read(self)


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
        "incomplete_results": page.get("incomplete_results").maybe(Json.flag) or False,
        "prs": [_found_pr(item) for item in page["items"].items()],
    }


def _actor(raw: Json) -> Actor:
    login = raw["login"].text()
    return Actor(login, raw["__typename"].text() == "Bot" or login.endswith("[bot]"))


def _author(raw: Json) -> Actor:
    return raw["author"].maybe(_actor) or GHOST


def _reviewer(raw: Json) -> str | None:
    reviewer = raw["requestedReviewer"]
    # a type the query does not name, such as an enterprise team, has only its __typename
    return reviewer.maybe(
        lambda r: (
            r.get("login").maybe(Json.text)
            or r.get("slug").maybe(Json.text)
            or r["__typename"].text()
        )
    )


def _thread(raw: Json) -> Thread:
    comments = raw["comments"]["nodes"].maybe(Json.items) or []
    # a pending comment is a draft that only its author sees, so it answers nothing yet
    while comments and comments[-1].maybe(lambda c: c["state"].text()) == "PENDING":
        comments.pop()
    return Thread(
        resolved=raw["isResolved"].flag(),
        last_author=comments[-1].maybe(_author) if comments else None,
    )


def _review(raw: Json) -> Review:
    return Review(
        author=_author(raw),
        state=raw["state"].text(),
        submitted_at=raw["submittedAt"].maybe(Json.time),
        body=raw["body"].text(),
        commit=raw["commit"].maybe(lambda commit: commit["oid"].text()),
    )


def _comment(raw: Json) -> Comment:
    return Comment(_author(raw), raw["createdAt"].time(), raw["body"].text())


def _check(raw: Json) -> Check:
    kind = raw["__typename"]
    if kind.text() == "StatusContext":
        name = raw["context"].text()
        return Check(("status", name), name, raw["createdAt"].time(), raw["state"].text())
    if kind.text() != "CheckRun":
        raise kind.broken("CheckRun or StatusContext")
    name = raw["name"].text()
    run = raw["checkSuite"]["workflowRun"]
    done = raw["status"].text() == "COMPLETED"
    conclusion = raw["conclusion"].maybe(Json.text)
    return Check(
        key=(
            "check",
            name,
            run.maybe(lambda r: r["workflow"]["name"].text()),
            run.maybe(lambda r: r["event"].text()),
        ),
        name=name,
        started_at=raw["startedAt"].maybe(Json.time) or "",
        state=conclusion if done and conclusion else "PENDING",
    )


def _stack(raw: Json) -> Stack | None:
    # a server that predates stacks is read without these two fields
    position = raw.get("stackEntry")
    return raw.get("stack").maybe(
        lambda s: Stack(s["number"].number(), s["size"].number(), position["position"].number())
    )


def _below(raw: Json) -> list[int]:
    nodes = raw["associatedPullRequests"]["nodes"].maybe(Json.items) or []
    # a head ref lives in this repository, so a PR across repositories is one into another
    # repository; a PR the reader may not see is null
    return [
        n["number"].number()
        for n in nodes
        if n.maybe(lambda pr: not pr["isCrossRepository"].flag())
    ]


def _all_nodes(
    connection: Json, read: Callable[[Json], Shape], next_page: Callable[[str], Json]
) -> tuple[list[Shape], bool]:
    """The nodes of every page, and False when it had to stop before the last one."""
    nodes = [read(node) for node in connection["nodes"].items()]
    seen: set[str] = set()
    while connection["pageInfo"]["hasNextPage"].flag():
        cursor = connection["pageInfo"]["endCursor"].maybe(Json.text)
        # a cursor that came before would be answered with the same page for ever
        if cursor is None or cursor in seen or len(seen) + 1 == MAX_PAGES:
            return nodes, False
        seen.add(cursor)
        connection = next_page(cursor)
        nodes += [read(node) for node in connection["nodes"].items()]
    return nodes, True


def _has_checks(contexts: Json) -> bool:
    """False for a single page without a list, which has no checks to show."""
    if contexts.get("nodes").maybe(Json.items) is not None:
        return True
    return contexts.get("pageInfo").maybe(lambda page: page["hasNextPage"].flag()) or False


def _pull_request(raw: Json, next_page: Callable[[str, str], Json]) -> PullRequest:
    """A first read as a PR. `next_page` gets a connection's name and the cursor to go on from."""
    incomplete: list[str] = []

    def every(
        connection: Json, name: str, label: str, read: Callable[[Json], Shape]
    ) -> list[Shape]:
        nodes, whole = _all_nodes(connection, read, lambda after: next_page(name, after))
        if not whole:
            incomplete.append(label)
        return nodes

    requested = every(raw["reviewRequests"], "reviewRequests", "requested reviewers", _reviewer)
    threads = every(raw["reviewThreads"], "reviewThreads", "review threads", _thread)
    reviews = every(raw["reviews"], "reviews", "reviews", _review)
    comments = every(raw["comments"], "comments", "comments", _comment)
    checks: list[Check] = []
    commits = raw["commits"]["nodes"].maybe(Json.items) or []
    rollup = commits[-1]["commit"]["statusCheckRollup"].maybe(Json.as_root) if commits else None
    if rollup and _has_checks(rollup["contexts"]):
        checks = every(rollup["contexts"], "contexts", "checks", _check)
    return PullRequest(
        number=raw["number"].number(),
        title=raw["title"].text(),
        url=raw["url"].text(),
        draft=raw["isDraft"].flag(),
        state=raw["state"].text(),
        created_at=raw["createdAt"].time(),
        base=raw["baseRefName"].text(),
        head=raw["headRefOid"].text(),
        mergeable=raw["mergeable"].text(),
        merge_state=raw["mergeStateStatus"].text(),
        decision=raw["reviewDecision"].maybe(Json.text),
        author=_author(raw),
        default_branch=raw["repository"]["defaultBranchRef"].maybe(lambda ref: ref["name"].text()),
        below=raw["baseRef"].maybe(_below) or [],
        stack=_stack(raw),
        requested=sorted(filter(None, requested)),
        threads=threads,
        reviews=reviews,
        comments=comments,
        checks=checks,
        incomplete=incomplete,
    )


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


def _ts(s: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))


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


def body_findings(body: str) -> int:
    """Findings listed in a CodeRabbit review body that have no review thread of their own."""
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
    me = pr.author.login
    reviews = [(at, r) for r in pr.reviews if (at := r.submitted_at)]

    mine = [c.created_at for c in pr.comments if c.author.login == me]
    mine += [at for at, r in reviews if r.author.login == me]
    last_mine = max(mine, default="")

    open_threads = sum(
        1 for t in pr.threads if not t.resolved and t.last_author and t.last_author.login != me
    )

    human = [(at, r) for at, r in reviews if not r.author.is_bot and r.author.login != me]
    latest: dict[str, Review] = {}
    for _, r in sorted(human, key=lambda submitted: submitted[0]):
        if r.state in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            latest[r.author.login] = r
    changes_requested = sorted(a for a, r in latest.items() if r.state == "CHANGES_REQUESTED")
    approvals = [r for r in latest.values() if r.state == "APPROVED"]

    bot_findings = sum(
        body_findings(r.body) for at, r in reviews if r.author.is_bot and at > last_mine
    )
    # findings that do not fit a review body arrive as separate issue comments
    bot_findings += sum(
        body_findings(c.body)
        for c in pr.comments
        if c.author.is_bot and CODERABBIT_OVERFLOW in c.body and c.created_at > last_mine
    )
    human_review_bodies = sum(
        1 for at, r in human if r.state == "COMMENTED" and r.body.strip() and at > last_mine
    )
    open_comments = sum(
        1
        for c in pr.comments
        if not c.author.is_bot and c.author.login != me and c.created_at > last_mine
    )
    paused_at = max(
        (c.created_at for c in pr.comments if c.author.is_bot and CODERABBIT_PAUSED.search(c.body)),
        default="",
    )
    # the pause notice quotes the resume command itself, so only a human's command counts
    resumed_at = max(
        (
            c.created_at
            for c in pr.comments
            if not c.author.is_bot and CODERABBIT_RESUME in c.body.lower()
        ),
        default="",
    )

    since = max((at for at, _ in human), default=pr.created_at)
    waiting_days = (now - _ts(since)).days

    approval: Literal["head", "stale"] | None = None
    if approvals:
        approval = "head" if any(r.commit == pr.head for r in approvals) else "stale"
    review: ReviewState = (
        "not ok" if changes_requested else "ok" if approvals else "comment" if human else "n/a"
    )

    conflict: bool | None
    if pr.mergeable == "CONFLICTING" or pr.merge_state == "DIRTY":
        conflict = True
    elif pr.mergeable == "UNKNOWN":
        conflict = None
    else:
        conflict = False

    newest: dict[tuple[str | None, ...], Check] = {}
    for check in pr.checks:
        if check.key not in newest or check.started_at >= newest[check.key].started_at:
            newest[check.key] = check
    ci_failing = sorted({c.name for c in newest.values() if c.state in FAILING})
    ci_pending = sorted(c.name for c in newest.values() if c.state in ("PENDING", "EXPECTED"))

    stacked_on = pr.base if pr.default_branch and pr.base != pr.default_branch else None
    # never a parent for a PR into the default branch, even when that is another PR's head
    parent = next(iter(pr.below), None) if stacked_on else None

    summary: Summary = {
        "number": pr.number,
        "title": pr.title,
        "url": pr.url,
        "draft": pr.draft,
        "state": pr.state,
        "head": pr.head[:12],
        "decision": pr.decision,
        "open_threads": open_threads,
        "bot_findings": bot_findings,
        "human_review_bodies": human_review_bodies,
        "open_comments": open_comments,
        "changes_requested": changes_requested,
        "bot_paused": paused_at > resumed_at,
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
        "base": pr.base,
        "stacked_on": stacked_on,
        "parent": parent,
        "stack": pr.stack.number if pr.stack else None,
        "stack_position": pr.stack.position if pr.stack else None,
        "stack_size": pr.stack.size if pr.stack else None,
        "requested": pr.requested,
    }
    if pr.incomplete:
        summary["incomplete"] = pr.incomplete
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


def graphql(query: str, **variables: str | int) -> Json:
    args = ["api", "graphql", "--raw-field", f"query={query}"]
    for key, value in variables.items():
        # --field would turn a numeric-looking owner or repository name into an Int
        args += ["--field" if isinstance(value, int) else "--raw-field", f"{key}={value}"]
    return _answer(gh(*args))["data"]["repository"]


def fetch(repo: str, number: int) -> PullRequest:
    global STACK_FIELDS
    owner, name = repo.split("/", 1)
    try:
        read = graphql(first_query(), owner=owner, name=name, number=number)
    except RuntimeError as e:
        if not (STACK_FIELDS and NO_STACK_FIELD.search(str(e))):
            raise
        STACK_FIELDS = ""
        read = graphql(first_query(), owner=owner, name=name, number=number)
    pr = read["pullRequest"].as_root()

    def next_page(connection: str, after: str) -> Json:
        if connection == "contexts":
            head = pr["headRefOid"].text()
            page = graphql(checks_page_query(), owner=owner, name=name, head=head, after=after)
            return page["object"]["statusCheckRollup"]["contexts"]
        query = pr_page_query(connection)
        page = graphql(query, owner=owner, name=name, number=number, after=after)
        return page["pullRequest"][connection]

    return _pull_request(pr, next_page)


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
        return "🔴 " + ", ".join(s["ci_failing"])
    if s["ci_pending"]:
        return f"🟡 pending {len(s['ci_pending'])}"
    return "🟢" if s["ci_total"] else "—"


def cell_review(s: Summary) -> str:
    # a plain check without an emoji form: one cell wide, drawn in the text colour
    stale = s["review"] == "ok" and s["approval"] == "stale"
    return "✓" if stale else REVIEW_EMOJI[s["review"]]


def in_stack(s: Summary) -> bool:
    return bool(s["stack"] or s["parent"])


def cell_stack(s: Summary, place: Place, below: bool = False) -> str:
    """`below`: a listed PR sits on this one, which makes it the bottom of a stack."""
    if not (in_stack(s) or below):
        return "—"
    _, kind, number = place.group
    # built from the PR's own URL, so the link stays on the server and repository name the PR came
    # from
    server_repo = s["url"].rsplit("/pull/", 1)[0]
    # a native stack number is not a PR, so only a manual stack's PR gets the `#`
    if kind == "stack":
        return f"[{number}]({server_repo}/stack/{number})"
    return f"[#{number}]({server_repo}/pull/{number})"


def cell_notes(s: Summary, cyclic: bool = False) -> str:
    notes = []
    if s["state"] != "OPEN":
        notes.append(s["state"].lower())
    if s["draft"]:
        notes.append("draft")
    if s["decision"] and s["decision"] != IMPLIED_DECISION[s["review"]]:
        notes.append(s["decision"])
    if s["stacked_on"] and not s["parent"]:
        notes.append(f"base {s['stacked_on']}")
    if cyclic:
        notes.append("its chain of bases runs in a circle")
    if s["requested"]:
        shown = s["requested"][:3]
        more = len(s["requested"]) - len(shown)
        notes.append("requested: " + ", ".join(shown) + (f" +{more}" if more else ""))
    if s["bot_paused"]:
        notes.append("bot reviews paused")
    if "incomplete" in s:
        notes.append("not read to the end: " + ", ".join(s["incomplete"]))
    return "; ".join(notes) or "—"


def _row(*cells: str) -> str:
    return "| " + " | ".join(c.replace("|", "\\|") for c in cells) + " |"


def _parent_key(repo: str, s: Summary) -> tuple[str, int | None]:
    return repo.lower(), s["parent"]


@dataclass(frozen=True)
class Place:
    """Where a row stands: its stack and its height in it from the trunk up."""

    group: tuple[str, str, int]
    height: int
    # its height above the lowest listed row of its native stack, 0 outside one
    rise: int
    # a native stack in the way down stands on another PR of the table
    joined: bool
    # the way down comes back to a PR it has passed
    cyclic: bool


def _bottoms(listed: dict[tuple[str, int | None], Summary]) -> dict[tuple[str, int], Summary]:
    """The lowest listed row of each native stack."""
    bottoms: dict[tuple[str, int], Summary] = {}
    for (repo, _), s in sorted(listed.items(), key=lambda row: row[1]["stack_position"] or 0):
        if s["stack"]:
            bottoms.setdefault((repo, s["stack"]), s)
    return bottoms


def _way_down(
    repo: str,
    s: Summary,
    listed: dict[tuple[str, int | None], Summary],
    bottoms: dict[tuple[str, int], Summary],
) -> tuple[list[Summary], bool]:
    """The listed rows under `s`, itself first, and whether they come back to one of them.

    A native stack is one step, down to the PR its lowest row stands on. It ends the way when that
    PR is not listed or the stack is not in `bottoms`.
    """
    way = [s]
    while True:
        at = way[-1]
        if at["stack"]:
            if (repo.lower(), at["stack"]) not in bottoms:
                return way, False
            at = bottoms[repo.lower(), at["stack"]]
        below = listed.get(_parent_key(repo, at))
        if below is None:
            return way, False
        if any(below is passed for passed in way):
            return way, True
        way.append(below)


def _place(
    repo: str,
    s: Summary,
    listed: dict[tuple[str, int | None], Summary],
    bottoms: dict[tuple[str, int], Summary],
) -> Place:
    way, cyclic = _way_down(repo, s, listed, bottoms)
    if cyclic:
        # there is no bottom to join, so each native stack stays on its own
        bottoms = {}
        way, _ = _way_down(repo, s, listed, bottoms)

    def rise(row: Summary) -> int:
        lowest = bottoms.get((repo.lower(), row["stack"] or 0), row)
        return (row["stack_position"] or 0) - (lowest["stack_position"] or 0)

    *above, bottom = way
    height = sum(rise(row) + 1 for row in above) + (bottom["stack_position"] or 0)
    # a parent left at the bottom of the way is an open PR outside the table: the stack is named
    # after it
    group = (
        (repo.lower(), "stack", bottom["stack"])
        if bottom["stack"]
        else (repo.lower(), "pr", bottom["parent"] or bottom["number"])
    )
    return Place(group, height, rise(s), any(row["stack"] for row in above), cyclic)


def _places(rows: list[tuple[str, Summary | ErrorRow]]) -> dict[int, Place]:
    """The place of each row by its index; an error row has none."""
    listed: dict[tuple[str, int | None], Summary] = {
        (repo.lower(), s["number"]): s for repo, s in rows if "error" not in s
    }
    bottoms = _bottoms(listed)
    return {
        i: _place(repo, s, listed, bottoms) for i, (repo, s) in enumerate(rows) if "error" not in s
    }


def stack_order(rows: list[tuple[str, Summary | ErrorRow]]) -> list[tuple[str, Summary | ErrorRow]]:
    """`rows` with each stack kept together where its first row stands, from the trunk up."""
    places = _places(rows)
    joined = {place.group for place in places.values() if place.joined}
    groups: dict[int | tuple[str, str, int], list[tuple[tuple[int, int, int], int]]] = {}
    for i, (_, s) in enumerate(rows):
        if "error" in s:
            groups[i] = [((0, 0, 0), i)]
            continue
        place = places[i]
        order = (place.height, 0, 0)
        if place.group in joined:
            # each native stack stays in one piece, at the height of its lowest row
            order = (place.height - place.rise, s["stack"] or 0, place.rise)
        groups.setdefault(place.group, []).append((order, i))
    return [rows[i] for members in groups.values() for _, i in sorted(members)]


def render(rows: list[tuple[str, Summary | ErrorRow]]) -> str:
    parents = {_parent_key(repo, s) for repo, s in rows if "error" not in s}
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
    places = _places(rows)
    for i, (repo, s) in enumerate(rows):
        if "error" in s:
            blank = [""] * (len(header) - 2)
            lines.append(_row(f"{repo}#{s['number']}", f"error: {s['error']}", *blank))
            continue
        waiting = f"{s['waiting_days']}d since {s['waiting_since']} {s['since']}"
        conflict = "—"
        if s["state"] == "OPEN":
            conflict = {True: "yes", False: "no", None: "unknown"}[s["conflict"]]
        below = (repo.lower(), s["number"]) in parents
        stack = [cell_stack(s, places[i], below)] if stacked else []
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
                cell_notes(s, places[i].cyclic),
            )
        )
    return "\n".join(lines)


def problem(e: Exception) -> str:
    """One line that says what went wrong with a PR."""
    known = isinstance(e, (RuntimeError, ValueError))
    text = str(e) if known else f"cannot read this PR: {type(e).__name__}: {e}"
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
