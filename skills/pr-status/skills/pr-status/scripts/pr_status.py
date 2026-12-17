#!/usr/bin/env python3
"""Status table of open pull requests: unanswered review items, CI, conflicts, waiting time."""
import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import time

# "Actionable comments posted: N" counts inline threads, not findings left in the body
CODERABBIT_SECTIONS = re.compile(r"Actionable comments(?! posted)|Outside diff|Nitpick")
CODERABBIT_SECTION_COUNT = re.compile(r"(?:Outside diff range comments|Nitpick comments)\s*\((\d+)\)")
CODERABBIT_OWN_THREAD = ("#discussion_r", "actionable-inline:")
CODERABBIT_LAYOUT_V1 = "actionable-findings-layout:v1"
CODERABBIT_FINDING = "<!-- cr-comment:v1:"
CODERABBIT_OVERFLOW = "<!-- coderabbit-collapsed-overflow:v1:"
# classic headings only, with no markup in the summary: mostly confirmations and repeats, so the
# occasional downgraded finding inside goes uncounted
CODERABBIT_NOT_FINDINGS = re.compile(r"<summary>[^<]*(?:Additional|Duplicate) comments \(\d+\)</summary>")
BLOCKQUOTE = re.compile(r"<(/?)blockquote>")
CODERABBIT_ROW = "<!-- actionable-architecture-row:start"
CODERABBIT_ROW_END = "<!-- actionable-architecture-row:end -->"
# right after the row, as <em>…</em> inside a definition list or as _…_ without one
CODERABBIT_ROW_INLINE = re.compile(r"\s*(?:<em>|_)?Also flagged inline")
CODERABBIT_PAUSED = re.compile(r"paused (automatic|auto)[ -]?reviews", re.IGNORECASE)
CODERABBIT_RESUME = "@coderabbitai resume"
FAILING = {"FAILURE", "TIMED_OUT", "STARTUP_FAILURE", "ACTION_REQUIRED", "CANCELLED", "STALE", "ERROR"}
REVIEW_EMOJI = {"n/a": "➖", "ok": "✅", "not ok": "❌", "comment": "💬"}
# GitHub's review decision that agrees with each state; any other decision goes to Notes
IMPLIED_DECISION = {"ok": "APPROVED", "not ok": "CHANGES_REQUESTED", "comment": "REVIEW_REQUIRED", "n/a": "REVIEW_REQUIRED"}

PAGE_SIZE = 100
DISCOVERY_LIMIT = 300
PR_FIELDS = ("number title url isDraft state createdAt baseRefName headRefOid mergeable mergeStateStatus reviewDecision"
             " author { login __typename } repository { defaultBranchRef { name } }"
             # only the first 10 open PRs from the base branch, those into other repositories too; page if they crowd it
             " baseRef { associatedPullRequests(states: OPEN, first: 10) { nodes { number isCrossRepository } } }")
# cleared for the rest of the run by the first server that predates stacked pull requests
STACK_FIELDS = " stack { number size } stackEntry { position }"
NO_STACK_FIELD = re.compile(r"Field 'stack(?:Entry)?' doesn't exist on type 'PullRequest'")
PR_CONNECTIONS = {
    "reviewRequests": ("requestedReviewer { __typename ... on User { login } ... on Bot { login } ... on Mannequin { login }"
                       " ... on Team { slug } }"),
    "reviewThreads": "isResolved comments(last: 1) { nodes { author { login __typename } createdAt } }",
    "reviews": "author { login __typename } state submittedAt body commit { oid }",
    "comments": "author { login __typename } createdAt body",
}
CHECK_FIELDS = ("__typename ... on CheckRun { name conclusion status startedAt"
                " checkSuite { workflowRun { event workflow { name } } } }"
                " ... on StatusContext { context state createdAt }")


def _page(name, fields, after=False):
    cursor = ", after: $after" if after else ""
    return f"{name}(first: {PAGE_SIZE}{cursor}) {{ pageInfo {{ hasNextPage endCursor }} nodes {{ {fields} }} }}"


def _query(variables, selection):
    return f"query({variables}) {{ repository(owner: $owner, name: $name) {{ {selection} }} }}"


def first_query():
    connections = " ".join(_page(n, f) for n, f in PR_CONNECTIONS.items())
    rollup = f"statusCheckRollup {{ {_page('contexts', CHECK_FIELDS)} }}"
    return _query("$owner: String!, $name: String!, $number: Int!",
                  f"pullRequest(number: $number) {{ {PR_FIELDS}{STACK_FIELDS} {connections}"
                  f" commits(last: 1) {{ nodes {{ commit {{ {rollup} }} }} }} }}")


def pr_page_query(name):
    return _query("$owner: String!, $name: String!, $number: Int!, $after: String!",
                  f"pullRequest(number: $number) {{ {_page(name, PR_CONNECTIONS[name], after=True)} }}")


def checks_page_query():
    # pinned to the head read first: a push between pages must not splice two commits' checks
    return _query("$owner: String!, $name: String!, $head: GitObjectID!, $after: String!",
                  "object(oid: $head) { ... on Commit { statusCheckRollup {"
                  f" {_page('contexts', CHECK_FIELDS, after=True)} }} }} }}")


def _login(actor):
    return (actor or {}).get("login") or "ghost"


def _is_bot(actor):
    return (actor or {}).get("__typename") == "Bot" or _login(actor).endswith("[bot]")


def _ts(s):
    return datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))


def _drop_sections(body, heading):
    """`body` without each section whose summary matches `heading`, up to the blockquote that closes it."""
    kept, pos = [], 0
    for m in heading.finditer(body):
        if m.start() < pos:
            continue
        kept.append(body[pos:m.start()])
        depth, pos = 0, len(body)
        for tag in BLOCKQUOTE.finditer(body, m.end()):
            depth += -1 if tag.group(1) else 1
            if depth == 0:
                pos = tag.end()
                break
    kept.append(body[pos:])
    return "".join(kept)


def body_findings(body):
    """Findings listed in a CodeRabbit review body that have no review thread of their own."""
    body = body or ""
    if CODERABBIT_LAYOUT_V1 not in body:
        body = _drop_sections(body, CODERABBIT_NOT_FINDINGS)
    if CODERABBIT_LAYOUT_V1 in body or CODERABBIT_FINDING in body or CODERABBIT_ROW in body:
        rows = body.split(CODERABBIT_ROW)[1:]
        # a row that repeats an inline comment of the same review is flagged so
        own_rows = sum(1 for row in rows if not CODERABBIT_ROW_INLINE.match(row.partition(CODERABBIT_ROW_END)[2]))
        return body.count(CODERABBIT_FINDING) + own_rows
    if not CODERABBIT_SECTIONS.search(body):
        return 0
    items = body.split("<li>")[1:]
    if not items:
        return sum(int(n) for n in CODERABBIT_SECTION_COUNT.findall(body)) or 1
    # an item that opens with a discussion link or an inline-comment marker is already a review thread
    return sum(1 for item in items if not any(m in item[:400] for m in CODERABBIT_OWN_THREAD))


def summarize(pr, now):
    me = _login(pr["author"])
    reviews = [r for r in pr["reviews"]["nodes"] if r.get("submittedAt")]
    comments = pr["comments"]["nodes"]

    mine = [c["createdAt"] for c in comments if _login(c["author"]) == me]
    mine += [r["submittedAt"] for r in reviews if _login(r["author"]) == me]
    last_mine = max(mine) if mine else ""

    open_threads = 0
    for t in pr["reviewThreads"]["nodes"]:
        last = (t["comments"]["nodes"] or [{}])[-1]
        if not t["isResolved"] and last and _login(last.get("author")) != me:
            open_threads += 1

    human = [r for r in reviews if not _is_bot(r["author"]) and _login(r["author"]) != me]
    latest = {}
    for r in sorted(human, key=lambda r: r["submittedAt"]):
        if r["state"] in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            latest[_login(r["author"])] = r
    changes_requested = sorted(a for a, r in latest.items() if r["state"] == "CHANGES_REQUESTED")
    approvals = [r for r in latest.values() if r["state"] == "APPROVED"]

    bot_findings = sum(body_findings(r["body"]) for r in reviews
                       if _is_bot(r["author"]) and r["submittedAt"] > last_mine)
    # findings that do not fit a review body arrive as separate issue comments
    bot_findings += sum(body_findings(c["body"]) for c in comments
                        if _is_bot(c["author"]) and CODERABBIT_OVERFLOW in (c["body"] or "")
                        and c["createdAt"] > last_mine)
    human_review_bodies = sum(1 for r in human
                              if r["state"] == "COMMENTED" and (r["body"] or "").strip()
                              and r["submittedAt"] > last_mine)
    open_comments = sum(1 for c in comments
                        if not _is_bot(c["author"]) and _login(c["author"]) != me
                        and c["createdAt"] > last_mine)
    paused_at = max((c["createdAt"] for c in comments
                     if _is_bot(c["author"]) and CODERABBIT_PAUSED.search(c["body"] or "")), default="")
    # the pause notice quotes the resume command itself, so only a human's command counts
    resumed_at = max((c["createdAt"] for c in comments
                      if not _is_bot(c["author"]) and CODERABBIT_RESUME in (c["body"] or "").lower()), default="")

    if human:
        since, kind = max(r["submittedAt"] for r in human), "review"
    else:
        since, kind = pr["createdAt"], "opened"
    waiting_days = (now - _ts(since)).days

    approval = None
    if approvals:
        on_head = any((r.get("commit") or {}).get("oid") == pr["headRefOid"] for r in approvals)
        approval = "head" if on_head else "stale"
    review = "not ok" if changes_requested else "ok" if approvals else "comment" if human else "n/a"

    if pr["mergeable"] == "CONFLICTING" or pr["mergeStateStatus"] == "DIRTY":
        conflict = True
    elif pr["mergeable"] == "UNKNOWN":
        conflict = None
    else:
        conflict = False

    newest = {}
    commit_nodes = pr["commits"]["nodes"]
    rollup = commit_nodes[-1]["commit"]["statusCheckRollup"] if commit_nodes else None
    for c in ((rollup or {}).get("contexts") or {}).get("nodes") or []:
        if c["__typename"] == "CheckRun":
            # the same key `gh pr checks` deduplicates by: one check per name, workflow and event
            run = (c.get("checkSuite") or {}).get("workflowRun") or {}
            name, at = c["name"], c.get("startedAt") or ""
            key = ("check", name, (run.get("workflow") or {}).get("name"), run.get("event"))
            state = c["conclusion"] if c["status"] == "COMPLETED" else "PENDING"
        else:
            name, at, state = c["context"], c.get("createdAt") or "", c["state"]
            key = ("status", name)
        if key not in newest or at >= newest[key][0]:
            newest[key] = (at, name, state or "PENDING")
    ci_failing = sorted({n for _, n, s in newest.values() if s in FAILING})
    ci_pending = sorted(n for _, n, s in newest.values() if s in ("PENDING", "EXPECTED"))

    default = ((pr.get("repository") or {}).get("defaultBranchRef") or {}).get("name")
    stacked_on = pr["baseRefName"] if default and pr["baseRefName"] != default else None
    # the parent is an open PR of this repository whose head branch is this PR's base, never one from the default
    # branch; the head ref lives here, so a PR across repositories is one into another repository
    heads = ((pr.get("baseRef") or {}).get("associatedPullRequests") or {}).get("nodes") or []
    parent = next((h["number"] for h in heads if not h["isCrossRepository"]), None) if stacked_on else None
    stack, entry = pr.get("stack") or {}, pr.get("stackEntry") or {}
    # a reviewer type the query does not name, such as an enterprise team, has only its __typename
    reviewers = (n.get("requestedReviewer") or {} for n in pr["reviewRequests"]["nodes"])
    requested = sorted(filter(None, (r.get("login") or r.get("slug") or r.get("__typename") for r in reviewers)))

    return {
        "number": pr["number"], "title": pr["title"], "url": pr["url"], "draft": pr["isDraft"],
        "state": pr["state"], "head": pr["headRefOid"][:12], "decision": pr["reviewDecision"],
        "open_threads": open_threads, "bot_findings": bot_findings,
        "human_review_bodies": human_review_bodies, "open_comments": open_comments,
        "changes_requested": changes_requested, "bot_paused": paused_at > resumed_at,
        "waiting_days": waiting_days, "waiting_since": kind, "since": since[:10],
        "author": me, "approval": approval, "review": review, "conflict": conflict,
        "ci_failing": ci_failing, "ci_pending": ci_pending, "ci_total": len(newest),
        "base": pr["baseRefName"], "stacked_on": stacked_on, "parent": parent,
        "stack": stack.get("number"), "stack_position": entry.get("position"), "stack_size": stack.get("size"),
        "requested": requested,
    }


def gh_host():
    return os.environ.get("GH_HOST") or "github.com"


def parse_ref(ref, default_repo):
    m = re.fullmatch(r"https://([^/]+)/([^/]+/[^/]+)/pull/(\d+)(?:[/?#].*)?", ref)
    if m:
        host = gh_host()
        if m.group(1).lower() != host.lower():
            raise ValueError(f"{ref} is on {m.group(1)}, but gh targets {host}; set GH_HOST to the PR's host")
        return m.group(2), int(m.group(3))
    m = re.fullmatch(r"([^/#\s]+/[^/#\s]+)#(\d+)", ref)
    if m:
        return m.group(1), int(m.group(2))
    if ref.isdigit():
        if not default_repo:
            raise ValueError(f"bare PR number {ref} needs exactly one --repo")
        return default_repo, int(ref)
    raise ValueError(f"cannot parse PR reference: {ref}")


def gh(*args):
    # pinned explicitly: unset, gh would fall back to the only host in its config rather than github.com
    env = dict(os.environ, GH_HOST=gh_host())
    r = subprocess.run(["gh", *args], capture_output=True, text=True, env=env)
    if r.returncode != 0:
        detail = r.stderr.strip() or f"gh {' '.join(args)} failed"
        try:
            # a REST error keeps its reason in the JSON body, not on stderr
            detail += "".join(f": {e['message']}" for e in json.loads(r.stdout)["errors"] if e["message"] not in detail)
        except (ValueError, KeyError, TypeError):
            pass
        raise RuntimeError(detail)
    return r.stdout


def team_members(team):
    org, slug = team.split("/", 1)
    try:
        return gh("api", "--paginate", f"orgs/{org}/teams/{slug}/members", "--jq", ".[].login").split()
    except RuntimeError as e:
        raise RuntimeError(f"--exclude-team {team}: {e}") from None


def grouped(query):
    """`query` in parentheses when it has operators or parentheses of its own, which AND would otherwise split.

    Only then: a server without GitHub's advanced issue search reads parentheses as words and finds nothing.
    """
    return f"( {query} )" if re.search(r"(?:^|\s)(?:OR|AND|NOT)(?:\s|$)|\(", query) else query


def search_page(q, page):
    # the REST search allows 30 calls a minute per user, shared with every other client of that user
    for wait in (60, 60, 0):
        try:
            return json.loads(gh("api", "--method", "GET", "search/issues", "--raw-field", f"q={q}",
                                 "--raw-field", "advanced_search=true", "--raw-field", "sort=created",
                                 "--raw-field", f"per_page={PAGE_SIZE}", "--raw-field", f"page={page}"))
        except RuntimeError as e:
            if not wait or "rate limit" not in str(e).lower():
                raise
            print(f"warning: GitHub's search rate limit is spent; retrying in {wait}s", file=sys.stderr)
            time.sleep(wait)


def discover(scopes, query, drafts):
    """Open PRs matching `query`, GitHub search syntax, in each scope (`repo:O/R` or `user:O`), the newest first."""
    found = []
    for scope in scopes:
        # the REST search takes the query word for word; gh search prs would quote words again, gh pr list rank them
        q = " ".join(filter(None, [grouped(query), scope, "is:pr is:open", "" if drafts else "draft:false"]))
        items, incomplete = [], False
        while True:
            page = search_page(q, len(items) // PAGE_SIZE + 1)
            items += page["items"]
            incomplete = incomplete or page.get("incomplete_results")
            if len(page["items"]) < PAGE_SIZE or len(items) >= DISCOVERY_LIMIT:
                break
        if incomplete:
            print(f"warning: the search for {scope} timed out; GitHub returned only part of it", file=sys.stderr)
        if page["total_count"] > len(items):
            print(f"warning: {page['total_count']} open PRs match {scope}; only the newest {len(items)} are listed",
                  file=sys.stderr)
        found += [(item["repository_url"].split("/repos/", 1)[1], item["number"]) for item in items]
    return found


def graphql(query, **variables):
    args = ["api", "graphql", "--raw-field", f"query={query}"]
    for key, value in variables.items():
        # --field would turn a numeric-looking owner or repository name into an Int
        args += ["--field" if isinstance(value, int) else "--raw-field", f"{key}={value}"]
    return json.loads(gh(*args))["data"]["repository"]


def _drain(connection, next_page):
    while connection and connection["pageInfo"]["hasNextPage"]:
        page = next_page(connection["pageInfo"]["endCursor"])
        connection["nodes"] += page["nodes"]
        connection["pageInfo"] = page["pageInfo"]


def fetch(repo, number):
    global STACK_FIELDS
    owner, name = repo.split("/", 1)
    try:
        pr = graphql(first_query(), owner=owner, name=name, number=number)["pullRequest"]
    except RuntimeError as e:
        if not (STACK_FIELDS and NO_STACK_FIELD.search(str(e))):
            raise
        STACK_FIELDS = ""
        pr = graphql(first_query(), owner=owner, name=name, number=number)["pullRequest"]
    for key in PR_CONNECTIONS:
        _drain(pr[key], lambda after, key=key: graphql(
            pr_page_query(key), owner=owner, name=name, number=number, after=after)["pullRequest"][key])
    commits = pr["commits"]["nodes"]
    rollup = commits[-1]["commit"]["statusCheckRollup"] if commits else None
    _drain((rollup or {}).get("contexts"), lambda after: graphql(
        checks_page_query(), owner=owner, name=name, head=pr["headRefOid"], after=after
    )["object"]["statusCheckRollup"]["contexts"])
    return pr


def cell_unanswered(s):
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


def cell_ci(s):
    if s["ci_failing"]:
        return "🔴 " + ", ".join(s["ci_failing"])
    if s["ci_pending"]:
        return f"🟡 pending {len(s['ci_pending'])}"
    return "🟢" if s["ci_total"] else "—"


def cell_review(s):
    # a plain check without an emoji form: one cell wide, drawn in the text colour
    return "✓" if s["review"] == "ok" and s["approval"] == "stale" else REVIEW_EMOJI[s["review"]]


def in_stack(s):
    return bool(s.get("stack") or s.get("parent"))


def cell_stack(repo, s, listed, below=False):
    """`below`: a listed PR sits on this one, which makes it the bottom of a manual stack."""
    if not (in_stack(s) or below):
        return "—"
    (_, kind, number), _ = _stack_group(repo, s, listed)
    # built from the PR's own URL, so the link stays on the server and repository name the PR came from
    server_repo = s["url"].rsplit("/pull/", 1)[0]
    # a native stack number is not a PR, so only a manual stack's PR gets the `#`
    if kind == "stack":
        return f"[{number}]({server_repo}/stack/{number})"
    return f"[#{number}]({server_repo}/pull/{number})"


def cell_notes(s):
    notes = []
    if s["state"] != "OPEN":
        notes.append(s["state"].lower())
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
    return "; ".join(notes) or "—"


def _row(*cells):
    return "| " + " | ".join(c.replace("|", "\\|") for c in cells) + " |"


def _parent_key(repo, s):
    return repo.lower(), s.get("parent")


def _listed(rows):
    return {(repo.lower(), s["number"]): s for repo, s in rows if "error" not in s}


def _stack_group(repo, s, listed):
    """The stack a row belongs to and its height in it from the trunk up, found by walking down through listed rows."""
    chain = [s]
    while not chain[-1].get("stack"):
        below = listed.get(_parent_key(repo, chain[-1]))
        if below is None or any(below is c for c in chain):
            break
        chain.append(below)
    bottom = chain[-1]
    if bottom.get("stack"):
        return (repo.lower(), "stack", bottom["stack"]), bottom["stack_position"] + len(chain) - 1
    # a parent left at the bottom of the walk is an open PR outside the table: the stack is named after it
    return (repo.lower(), "pr", bottom["parent"] or bottom["number"]), len(chain) - 1


def stack_order(rows):
    """`rows` with each stack kept together where its first row stands, from the trunk up."""
    listed = _listed(rows)
    groups = {}
    for i, (repo, s) in enumerate(rows):
        key, height = (i, 0) if "error" in s else _stack_group(repo, s, listed)
        groups.setdefault(key, []).append((height, repo, s))
    return [(repo, s) for members in groups.values() for _, repo, s in sorted(members, key=lambda m: m[0])]


def render(rows):
    parents = {_parent_key(repo, s) for repo, s in rows}
    listed = _listed(rows)
    stacked = any(in_stack(s) for _, s in rows if "error" not in s)
    several = len({s["author"] for _, s in rows if "error" not in s}) > 1
    header = ["PR", "Title", *(["Author"] if several else []), *(["Stack"] if stacked else []),
              "Waiting", "Rev", "CI", "Conflict", "Unanswered", "Notes"]
    lines = [_row(*header), _row(*["---"] * len(header))]
    for repo, s in rows:
        if "error" in s:
            lines.append(_row(f"{repo}#{s['number']}", f"error: {s['error']}", *[""] * (len(header) - 2)))
            continue
        waiting = f"{s['waiting_days']}d since {s['waiting_since']} {s['since']}"
        conflict = {True: "yes", False: "no", None: "unknown"}[s["conflict"]] if s["state"] == "OPEN" else "—"
        below = (repo.lower(), s["number"]) in parents
        stack = [cell_stack(repo, s, listed, below)] if stacked else []
        author = [s["author"]] if several else []
        lines.append(_row(f"[{repo}#{s['number']}]({s['url']})", s["title"], *author, *stack, waiting, cell_review(s),
                          cell_ci(s), conflict, cell_unanswered(s), cell_notes(s)))
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("prs", nargs="*", help="PR refs: owner/repo#N, URL, or N with a single --repo")
    ap.add_argument("--repo", action="append", default=[], help="owner/repo to scan (repeatable)")
    ap.add_argument("--org", action="append", default=[], help="owner whose repos to scan (repeatable)")
    ap.add_argument("--author", help="PR author to scan for, short for --search author:LOGIN; default @me")
    ap.add_argument("--search", help="GitHub search qualifiers for --repo/--org scans; replaces the default author")
    ap.add_argument("--exclude-team", action="append", default=[], metavar="ORG/TEAM",
                    help="drop PRs by the team's members from scans (repeatable)")
    ap.add_argument("--include-drafts", action="store_true", help="include drafts found by --repo/--org")
    ap.add_argument("--exclude", action="append", default=[], help="PR refs to drop (repeatable)")
    ap.add_argument("--format", choices=("markdown", "json"), default="markdown")
    a = ap.parse_args()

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

    def query():
        terms = [f"author:{a.author}"] if a.author else []
        terms += [f"-author:{login}" for team in a.exclude_team for login in team_members(team)]
        # AND binds tighter than OR, so a search with OR joined to more terms keeps its own group
        return " ".join(filter(None, [grouped(search) if terms else search, *terms]))

    try:
        if a.repo and not a.prs or a.org:
            scopes = [f"repo:{r}" for r in (a.repo if not a.prs else [])] + [f"user:{o}" for o in a.org]
            targets += discover(scopes, query(), a.include_drafts)
        if not (a.prs or a.repo or a.org):
            repo = json.loads(gh("repo", "view", "--json", "nameWithOwner"))["nameWithOwner"]
            targets = discover([f"repo:{repo}"], query(), a.include_drafts)
    except (RuntimeError, ValueError, KeyError) as e:
        ap.exit(1, f"{ap.prog}: error: {e}\n")
    # GitHub names are case-insensitive; search returns the canonical case, --repo and --exclude what was typed
    unique = {}
    for repo, number in targets:
        unique.setdefault((repo.lower(), number), (repo, number))
    targets = sorted(t for k, t in unique.items() if k not in drop)

    now = datetime.datetime.now(datetime.timezone.utc)
    rows = []
    for repo, number in targets:
        try:
            s = summarize(fetch(repo, number), now)
            if s["conflict"] is None and s["state"] == "OPEN":
                # GitHub computes mergeability on the first read; the second read usually has it
                time.sleep(3)
                s = summarize(fetch(repo, number), now)
            rows.append((repo, s))
        except (RuntimeError, KeyError, TypeError, ValueError) as e:
            rows.append((repo, {"number": number, "error": str(e).splitlines()[0][:120]}))

    rows = stack_order(rows)
    print(json.dumps([dict(s, repo=r) for r, s in rows], ensure_ascii=False, indent=1)
          if a.format == "json" else render(rows))
    return 1 if any("error" in s for _, s in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
