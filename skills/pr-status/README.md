# pr-status

One table row per open pull request: what is still unanswered, where human review stands, whether CI is red or pending, whether the branch conflicts, how long it has waited for review, and which stack it belongs to. The script only reports; deciding what to do with each row is left to the conversation.

## Installation

```bash
/plugin marketplace add lexfrei/ccc
/plugin install pr-status@claude-code-companions
```

Requirements: the [GitHub CLI](https://cli.github.com/) (`gh`), authenticated for the host, and Python 3.8 or newer. The script uses only the standard library. For GitHub Enterprise Server, export `GH_HOST=<host>`.

## Skill

### pr-status

Invoke with `/pr-status:pr-status`, or ask for an overview of your open PRs, what is still hanging, or the state of several named PRs.

Scope is chosen from the request: `--repo OWNER/REPO` and `--org OWNER` (both repeatable) list open PRs, positional refs (`OWNER/REPO#N`, a PR URL, or a bare `N` with a single `--repo`) name PRs directly, and with no scope the current repository is scanned. Drafts are skipped unless `--include-drafts` is passed or the PR is named explicitly; `--exclude REF` drops PRs; only your own PRs are listed unless `--search='QUERY'` (GitHub search syntax, for example `-author:app/renovate` or `author:a OR author:b`) or `--author LOGIN` says otherwise, and `--exclude-team ORG/TEAM` leaves out the members of a team, an extension of this script rather than a gh qualifier; `--format json` prints the data instead of a markdown table.

Each row reports:

- the human review state as an emoji: ❌ a change request stands, ✅ approved (a plain ✓ when no standing approval is on the head), 💬 only comment reviews or a dismissed decision, ➖ no human review yet;
- the stack, in a column that appears only when a row belongs to one: GitHub's native stack number linked to the stack's page (it opens only when signed in to GitHub, and its address format is taken from the web interface because neither the API nor the documentation gives one), or `#N` for a manual stack whose base is the head branch of another open PR of the same repository, named after and linked to the PR at its bottom; a native stack that stands on another listed PR joins that PR's stack under one label; every row of a stack shows the same label, and the rows are listed together from the trunk up;
- unresolved review threads whose last submitted comment is not the author's;
- findings CodeRabbit left only in a review body or an overflow comment, minus items that already have a thread;
- reviewers whose change request still stands;
- human review bodies and issue comments posted after the author's last word;
- failing or pending checks, taking the newest run of each check on the head, with checks keyed by name, workflow and event as `gh pr checks` keys them;
- merge conflicts, days waiting since the last human review or since opening, a base other than the default branch that is not the head branch of another open PR of the same repository, requested reviewers, a note when CodeRabbit paused its reviews, and `merged` or `closed` for a named PR that is no longer open.

The column semantics, the CodeRabbit-only body parsing and the known limits are in [SKILL.md](skills/pr-status/SKILL.md).

The script runs on its own from the plugin directory:

```bash
python3 -I skills/pr-status/scripts/pr_status.py --repo OWNER/REPO
python3 -I skills/pr-status/scripts/test_pr_status.py
```

## JSON output

`--format json` prints an array in table order. A row that could not be read has the keys `number`, `error` and `repo` and nothing else; any other row has every key listed in [SKILL.md](skills/pr-status/SKILL.md#json-output), with its type and whether it can be null. The extra key `incomplete` appears only when part of the row was not read to the end. Answers from `gh` are checked in one place when they are decoded, so a field of the wrong type gives an error row, never a null in a key documented as not null.

## When something goes wrong

- `gh` is not installed or cannot be run: one message on stderr and exit 1.
- A search answer that is not a list of PRs: one message that names the field, and exit 1.
- One PR cannot be read or shown: its row becomes an error row that names the field or gives the message from `gh`, the other rows are printed as usual, and the script exits 1.
- An account that was deleted: GitHub sends no author at all, and the script shows the login `ghost`, as GitHub's pages do. An author with an empty login is a different answer, and the script shows it as it came, an empty name. GitHub does not allow an account without a login, so no real account should look like that.
- Reading the later pages of one PR's reviews, comments, threads, checks or requested reviewers leads nowhere new, or passes 100 pages: the script stops there, keeps what it has read, and the row says what was not read to the end.

## Type checks and linting

The script and its tests pass these commands, run from the plugin directory. The tests need Python 3.9 or newer.

```bash
uvx mypy --strict skills/pr-status/scripts/*.py
uvx ruff check --isolated --line-length 100 --select E,F,W,I,B,UP,SIM,RUF,ANN skills
uvx ruff format --isolated --line-length 100 --check skills
```
