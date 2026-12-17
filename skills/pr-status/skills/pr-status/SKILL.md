---
name: pr-status
description: Status table of open pull requests across one or more GitHub repositories or organizations, or of an explicit PR list, for your own PRs or for authors chosen with GitHub search syntax — unanswered review items (unresolved threads, findings that live only in bot review bodies, standing change requests, review and issue comments since the author's last word), red or pending CI, merge conflicts, days waiting since the last human review (or since opening), the human review state with stale approvals, stacks listed in stack order, and requested reviewers. Drafts are excluded unless asked for. TRIGGER when the user asks for an overview or a table of their open PRs or of other authors' open PRs in a repository or organization, everyone's or with a team left out, what is hanging or still needs an answer across their PRs, or names several PRs and asks for their state. DO NOT TRIGGER for reviewing one PR's code (use a review skill), for a TLDR of PR content, or for labeling.
---

# PR status table

Builds one table row per pull request from GitHub's GraphQL API. The script decides nothing; it only reports. What to do with each row is the conversation's job.

Requirements: the `gh` CLI, authenticated for the host, and Python 3.8 or newer with no third-party packages. Script paths below are relative to this skill's base directory; resolve them from there, not from the caller's working directory.

## Choosing the PRs

Resolve the scope from the request before running anything:

- **Repositories**: `--repo OWNER/REPO`, repeatable. Lists the open PRs in each that match the author choice below. When explicit PRs are also given, `--repo` only names the repository for bare numbers and is not scanned.
- **Organizations**: `--org OWNER`, repeatable. Uses GitHub search, so it covers every repository of that owner. It is scanned whether or not explicit PRs are given.
- **Explicit PRs**: positional `OWNER/REPO#N`, a PR URL, or a bare `N` when exactly one `--repo` is given. Explicit PRs are always included, drafts too.
- **Drafts** found by `--repo`/`--org` are skipped unless `--include-drafts` is passed; the search itself leaves them out, so they do not count toward the discovery limit. Pass it only when the user asks for drafts.
- **Exclusions**: `--exclude REF`, repeatable, same forms as explicit PRs; repository names match regardless of case. Use it when the user names a track or set to leave out, after mapping that set to PR numbers from context; do not guess membership — if it is unclear which PRs belong to the excluded set, ask.
- **Authors**: by default only your own PRs, `author:@me`. `--search='QUERY'` takes GitHub search syntax and replaces that default. Both scans send it to GitHub's REST search word for word, with the advanced issue syntax switched on, so `-author:app/renovate`, `author:a OR author:b`, `label:…`, `-label:…` and the other qualifiers work as on GitHub's search page, and `--repo` and `--org` read the same query the same way. A bot is written with its `app/` prefix; a query without `author:` covers every author, and `--search=''` lists everyone's open PRs. GitHub joins repeated `author:` qualifiers with AND, so several authors need `OR`. AND binds before OR, so `author:a OR author:b label:x` means `author:a OR (author:b label:x)`; parentheses group terms, `(author:a OR author:b) label:x`, though a qualifier value cannot hold them. Only double quotes quote, as in GitHub search. `--author LOGIN` is short for `author:LOGIN` and is added to the query when both are given; a query with `OR`, `AND`, `NOT` or parentheses goes into parentheses before the script adds its own terms. Write the query with `=`: argparse reads a value that starts with `-` and has no space as another option. The query and the team exclusion below apply to `--repo` and `--org` scans only; explicit PRs are always included.
- **Excluding a team**: `--exclude-team ORG/TEAM`, repeatable. This is the script's own extension, not a gh qualifier: GitHub search has no qualifier for team membership, so the script reads the team's members from `orgs/ORG/teams/TEAM/members` and adds one `-author:LOGIN` per member to the query. A team the token cannot read stops the run with exit 1.
- With no scope at all, the current directory's repository is scanned. A `--repo` or `--org` scan that finds nothing gives an empty table; it never falls back to the current repository.

## Running

```bash
python3 -I scripts/pr_status.py [--repo O/R ...] [--org O ...] [--author LOGIN] [--search='QUERY'] [--exclude-team ORG/TEAM ...] [--include-drafts] [--exclude REF ...] [PR ...]
```

`--format json` prints the same data as JSON for further processing, in table order: `author` is the PR author's login, `review` holds the state name (`n/a`, `ok`, `not ok`, `comment`), `base` is the base branch, `stack`, `stack_position`, `stack_size` and `parent` are null outside a stack, and `stacked_on` names any base other than the default branch, stack or not. Discovery costs at least one REST search call per `--repo` and `--org`, and one more per further 100 PRs. GitHub allows 30 search calls a minute per user, shared with that user's other clients; when they run out, the script waits a minute and tries again, twice at most. A PR that cannot be read becomes an error row, and the script then exits 1; a scan that fails, for example on a mistyped repository, stops the run with exit 1. Each PR costs one `gh api graphql` call plus one per further page of 100 review threads, reviews, issue comments, requested reviewers or checks; the read is repeated once when GitHub has not computed mergeability of an open PR yet. A server that predates stacked pull requests rejects the stack fields: the first read is then repeated once without them, and the rest of the run leaves them out.

## Reading the columns

Rows come sorted by repository and number, except that the rows of one stack are pulled together at the place of the first of them and run from the trunk up: the PR that sits on the trunk first, the top of the stack last. A native stack is ordered by its positions, a manual one by its chain of bases. "The author" below always means the author of that row's PR, not whoever runs the script.

- **Author**, shown only when the table holds PRs of more than one author: the PR author's login.
- **Stack**, shown only when a row belongs to a stack. A PR is in a stack when GitHub lists it in a native stack, or when its base is not the default branch and is the head branch of another open PR of the same repository, which makes a manual stack. `stack N, P of S, on X` names GitHub's stack number N, which takes a number from the sequence issues and PRs share but is not a PR, and the position P counted from 1 at the trunk out of the size S, both counting PRs of the stack that already merged. X is the parent, the open PR of the same repository whose head branch is this PR's base, or the base branch when there is none, which makes this PR the lowest open one. A manual stack shows only `on #N`; its lowest PR, which sits on a branch without a PR, shows `on <branch>` when a PR above it is in the table. A base other than the default branch without an open PR on it, such as a release branch, is not a stack and stays in Notes as `base …`.
- **Waiting**: whole days since the last review by a human other than the author; if there is none, since the PR was opened.
- **Rev**, the review state: human reviews only, as in the other columns; a bot's review and the author's own never count. ❌ `not ok`: a human change request still stands, whatever else was approved. ✅ `ok`: a human approval stands and no change request does. ✓ `ok` on an older commit: the same, but none of the standing approvals is on the head commit, so a push came after them; JSON has `approval: "stale"` there. 💬 `comment`: human reviews exist, but none stands as an approval or a change request: plain comment reviews, including ones that hold only inline comments, or a decision that was dismissed. ➖ `n/a`: no human review yet. The four states are emoji-presentation characters, so a terminal gives each two cells and Slack shows them as `:x:`, `:white_check_mark:`, `:speech_balloon:` and `:heavy_minus_sign:`. ✓ (U+2713) has no emoji form, so it stays one cell wide in the text colour and Slack leaves it as text; ✔ (U+2714) would turn into an emoji. A letter in a box such as 🄲 is not an emoji and depends on the font, and a regional indicator such as 🇨 joins the next one into a flag.
- **CI**: the newest run of each check on the head commit, so a rerun replaces its failed attempt. A check is keyed the way `gh pr checks` keys it: an Actions check by its name, workflow and triggering event, so a failure from a `pull_request` run is not hidden by a newer run of the same name from another event or workflow; a commit status by its context. 🔴 lists checks that did not pass (failure, timeout, startup failure, action required, cancelled, stale, error), 🟡 counts pending ones; neutral and skipped count as passed, as they do for required checks.
- **Conflict**: `yes` for a conflicting or dirty merge state, `unknown` when GitHub still has not computed it, `—` for a PR that is no longer open.
- **Unanswered**, counted against the author's last comment or review on the PR:
  - `changes requested: …` — human reviewers whose latest decisive review is a change request; a bot's change request is not listed. It stands until they approve or dismiss it, whatever the author replied.
  - `threads` — unresolved review threads whose last comment is not the author's.
  - `bot findings outside threads` — findings CodeRabbit left in a review body or an overflow comment without a thread of their own (see [Review bots](#review-bots)), posted after the author's last word. These never show up as threads.
  - `review comments` — non-empty bodies of human reviews submitted as plain comments, not approvals or change requests, after the author's last word.
  - `comments` — human issue comments after the author's last word.
- **Notes**: `merged` or `closed` for a PR named explicitly that is no longer open, draft, GitHub's review decision when it differs from the one the Rev column implies (`APPROVED` for ✅ and ✓, `CHANGES_REQUESTED` for ❌, `REVIEW_REQUIRED` for 💬 and ➖), such as `REVIEW_REQUIRED` next to ✅ when a branch rule wants more approvals or `APPROVED` next to ➖ when a bot's approval carries the decision, `base …` for a base other than the default branch that is not a stack, requested reviewers (first three, then `+N`), `bot reviews paused` when a bot posted CodeRabbit's pause notice (`paused automatic reviews`) and no human has commented `@coderabbitai resume` since.

## Review bots

Bots are recognised by GitHub's actor type, because GraphQL returns bot logins without the `[bot]` suffix. Their threads count like anyone else's. Their issue comments never count as `comments`; only CodeRabbit's overflow comments add to the bot findings below.

`bot findings outside threads` counts the findings CodeRabbit leaves outside any thread: outside-diff, nitpick, additional and follow-up comments, architecture findings, and actionable items it could not anchor to a line. Findings any bot posts as inline threads are already in the thread count. Only CodeRabbit's format is parsed, whichever bot account posts it, because the count rests on CodeRabbit's own markers; a list of configurable section names would not make another bot's format readable. These forms are read:

- A review body with an `actionable-findings-layout:v1`, `cr-comment:v1:` or `actionable-architecture-row:start` marker: one finding per `cr-comment:v1:` marker plus one per `actionable-architecture-row:start` row, except a row immediately followed by `Also flagged inline`, which repeats an inline comment of the same review. Items marked `actionable-inline:` have threads and are not counted.
- An issue comment from a bot carrying `coderabbit-collapsed-overflow:v1:`, where CodeRabbit puts the findings that did not fit the review body. It is read the same way and compared with the author's last word by its own posting time.
- An older review body without those markers: list items under the actionable, outside-diff and nitpick sections, minus items carrying a `#discussion_r` link or an `actionable-inline:` marker. A section without list items is counted by the `(N)` in its `Outside diff range comments` or `Nitpick comments` header, or as one finding when no header carries a count; the `Actionable comments posted: N` header counts inline threads and adds nothing.

In a body or comment without the `actionable-findings-layout:v1` marker, a section under a classic heading, `Additional comments (N)` or `Duplicate comments (N)` with no markup inside the summary, is skipped. Such a section holds mostly confirmations such as `LGTM!`, verification notes and repeats of earlier comments, and now and then a downgraded finding, which the column then misses: it undercounts there rather than counting confirmations. The current heading `Additional comments: N` is not skipped and its items count, as do `Additional comments` in the v1 layout. A body or comment in any other format counts zero, so a form outside this list makes the column come out short rather than adding findings. The markers are constants at the top of `scripts/pr_status.py`; supporting another form means adding its marker there with a test. A pause CodeRabbit announces only inside its walkthrough comment is not detected. An incremental CodeRabbit review with no new findings is written into its summary issue comment rather than a review body, so it adds nothing here.

## Limits

- One run talks to one host: the one in `GH_HOST`, or `github.com` when it is unset. The script passes that host to every `gh` call it makes, so `gh`'s own fallback to the only host it is logged in to does not apply. For GitHub Enterprise Server export `GH_HOST=<host>` before running, also when scanning the current repository; a PR URL on any other host is rejected.
- `--repo` and `--org` discovery lists at most 300 open PRs per repository or organization, the newest first. When more match, a warning on stderr gives the number that matched, and the older PRs are left out; when GitHub's search times out, a warning says the results are partial. Narrow it with `--search` or `--exclude-team`: both filter inside GitHub's search, before the limit applies.
- A login that search cannot see, such as a deleted account, a bot written without `app/` or a user the token may not see, fails the scan with GitHub's message `The listed users cannot be searched`, and so does a repository that does not exist; as one side of an `OR` such a login just matches nothing.
- Discovery reads GitHub's search index, so a PR opened moments ago may not be listed yet.
- `OR`, `AND` and parentheses rely on GitHub's advanced issue search, which the script requests and which was checked on github.com. A server without it rejects `OR` between qualifiers and reads parentheses as words, so such a query fails or comes back empty there; a query of qualifiers only, the default included, is sent without parentheses and reads the same on both.
- `NOT` applies to words only. A qualifier is excluded with `-`, as in `-author:x`; `NOT author:x` finds nothing, without an error.
- Architecture findings CodeRabbit lists as markdown bullets in a body without row markers, such as a `> [!WARNING]` list or an `Advisory architecture findings` block, are not counted.
- The parent in the Stack column is one open PR of the same repository whose head branch is the row's base; when several share that head branch, any one of them is named. Only the first 10 open PRs from that branch are read, including PRs into other repositories, so a branch that 10 or more PRs into other repositories use as their head can hide the parent.
- A manual stack whose middle PR is not in the table, such as a skipped draft, is listed as two groups; a native stack stays together by its number.
- A native stack that sits on the head branch of another listed PR forms its own group instead of following that PR; its Stack cell still names the PR.
- A review request for an enterprise team is listed by its type, `EnterpriseTeam`, not by name. The type exists on github.com and on GitHub Enterprise Server 3.22 and later, and naming it in the query would fail the whole read on older servers.

## Presenting

Show the table, then a short numbered list of what needs action, most actionable first: ready to merge, unanswered items, red CI, conflicts, then waiting on reviewers. A stacked PR is ready to merge only together with every open PR below it, since a stack merges from the trunk up. Answer in the user's language; the table headers may stay as printed.

"Answered" here means the author spoke after the item, not that the point was settled, and a bot body item without a thread link is a heuristic. Before telling the user something is answered or clean, open anything that looks borderline.

## Checks for changes to this skill

```bash
python3 -I scripts/test_pr_status.py
```
