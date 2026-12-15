# pr-status

One table row per open pull request: what is still unanswered, whether CI is red or pending, whether the branch conflicts, how long it has waited for review, and whether an approval predates the head. The script only reports; deciding what to do with each row is left to the conversation.

## Installation

```bash
/plugin marketplace add lexfrei/ccc
/plugin install pr-status@claude-code-companions
```

Requirements: the [GitHub CLI](https://cli.github.com/) (`gh`), authenticated for the host, and Python 3.8 or newer. The script uses only the standard library. For GitHub Enterprise Server, export `GH_HOST=<host>`.

## Skill

### pr-status

Invoke with `/pr-status:pr-status`, or ask for an overview of your open PRs, what is still hanging, or the state of several named PRs.

Scope is chosen from the request: `--repo OWNER/REPO` and `--org OWNER` (both repeatable) list the author's open PRs, positional refs (`OWNER/REPO#N`, a PR URL, or a bare `N` with a single `--repo`) name PRs directly, and with no scope the current repository is scanned. Drafts are skipped unless `--include-drafts` is passed or the PR is named explicitly; `--exclude REF` drops PRs; `--author` defaults to `@me`; `--format json` prints the data instead of a markdown table.

Each row reports:

- unresolved review threads whose last comment is not the author's;
- findings CodeRabbit left only in a review body or an overflow comment, minus items that already have a thread;
- reviewers whose change request still stands;
- human review bodies and issue comments posted after the author's last word;
- failing or pending checks, taking the newest run of each check on the head, with checks keyed by name, workflow and event as `gh pr checks` keys them;
- merge conflicts, days waiting since the last human review or since opening, an approval on an older commit, a base other than the default branch, requested reviewers, a note when CodeRabbit paused its reviews, and `merged` or `closed` for a named PR that is no longer open.

The column semantics, the CodeRabbit-only body parsing and the known limits are in [SKILL.md](skills/pr-status/SKILL.md).

The script runs on its own from the plugin directory:

```bash
python3 -I skills/pr-status/scripts/pr_status.py --repo OWNER/REPO
python3 -I skills/pr-status/scripts/test_pr_status.py
```
