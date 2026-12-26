#!/usr/bin/env python3
"""Runnable check for trailer_guard.py. Run: python3 test_trailer_guard.py"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Final

HOOK: Final[Path] = Path(__file__).with_name("trailer_guard.py")

SIGNOFF: Final[str] = "Signed-off-by: Test User <test@example.com>"
CLAUDE: Final[str] = "Assisted-By: Claude <noreply@anthropic.com>\n"

# Hermetic git: no user config (no gpg signing, no hooks), fixed identity.
GIT_ENV: Final[dict[str, str]] = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Test User",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test User",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def git(repo: str, *args: str) -> None:
    subprocess.run(
        ["git", "-C", repo, *args], check=True, env=GIT_ENV, capture_output=True, text=True
    )


def commit(repo: str, message: str, author: str | None = None) -> None:
    path = Path(repo) / "file.txt"
    with path.open("a") as fh:
        fh.write(message.splitlines()[0] + "\n")
    git(repo, "add", "file.txt")
    args = ["commit", "--quiet", "--message", message]
    if author:
        args.append(f"--author={author}")
    git(repo, *args)


def make_repo(tmp: str, base_signed: bool = True) -> str:
    """Repo with one commit on origin/main and HEAD on a branch above it."""
    repo = str(Path(tmp) / "repo")
    Path(repo).mkdir()
    git(repo, "init", "--quiet", "--initial-branch=main")
    git(repo, "config", "user.email", "test@example.com")
    base = "chore: base commit\n"
    if base_signed:
        base += "\n" + SIGNOFF + "\n"
    commit(repo, base)
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(repo, "checkout", "--quiet", "-b", "feature")
    return repo


def run_hook(repo: str, command: str = "git commit", event: str = "PostToolUse") -> tuple[int, str]:
    payload = {
        "hook_event_name": event,
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "cwd": repo,
    }
    done = subprocess.run(
        [sys.executable, str(HOOK)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=GIT_ENV,
    )
    return done.returncode, done.stderr


def test_clean_branch_is_silent() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        commit(repo, "feat: clean\n\n" + SIGNOFF + "\n")
        commit(repo, "feat: legacy trailer\n\nAssisted-by: LLM\n" + SIGNOFF + "\n")
        code, err = run_hook(repo)
        assert code == 0, err
        assert err == ""


def test_non_git_command_is_silent() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        commit(repo, "feat: bad\n\nClaude-Session: https://example.com/s/1\n")
        code, err = run_hook(repo, command="ls -la")
        assert code == 0, err


def test_read_only_git_command_is_silent() -> None:
    """A read cannot change the answer, so it must not repeat it."""
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        commit(repo, "feat: bad\n\nClaude-Session: https://example.com/s/1\n")
        for cmd in (
            "git log --oneline -5",
            "git status",
            "git diff HEAD~1",
            "git show HEAD",
            "git branch -a",
            "git archive HEAD",
            "git -C /elsewhere log",
            "gh stack view",
        ):
            code, err = run_hook(repo, command=cmd)
            assert code == 0, f"{cmd} fired: {err}"


def test_history_writing_git_command_is_reported() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        commit(repo, "feat: bad\n\nClaude-Session: https://example.com/s/1\n")
        for cmd in (
            "git commit --amend --no-edit",
            "git rebase main",
            "git cherry-pick abc1234",
            "git revert HEAD",
            "git merge main",
            "git reset --hard HEAD~1",
            "git checkout main",
            "git switch main",
            "git pull",
            "git -C . commit",
            "gh stack rebase",
        ):
            code, _ = run_hook(repo, command=cmd)
            assert code == 2, f"{cmd} stayed silent"


def test_a_command_that_only_mentions_git_is_silent() -> None:
    """The gate judges what the line runs, not what its text contains."""
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        commit(repo, "feat: bad\n\nClaude-Session: https://example.com/s/1\n")
        for cmd in (
            "grep -r git .",
            'echo "remember to git commit later"',
            "cd /home/x/git/proj && make",
            "git log --grep commit",
        ):
            code, err = run_hook(repo, command=cmd)
            assert code == 0, f"{cmd} fired: {err}"


def test_a_shell_that_runs_a_commit_is_reported() -> None:
    """Set-aside text is code again where its segment runs a shell."""
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        commit(repo, "feat: bad\n\nClaude-Session: https://example.com/s/1\n")
        for cmd in (
            "bash -c 'git commit --amend'",
            'eval "git rebase main"',
            "make build && git commit --amend",
        ):
            code, _ = run_hook(repo, command=cmd)
            assert code == 2, f"{cmd} stayed silent"


def test_missing_signoff_is_reported() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        commit(repo, "feat: forgot signoff\n")
        code, err = run_hook(repo)
        assert code == 2, err
        assert "Signed-off-by" in err
        assert "forgot signoff" in err
        assert "--exec" in err
        assert "git rebase --signoff" not in err


def test_claude_session_trailer_is_reported() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        commit(
            repo,
            "feat: leaks session\n\n"
            + SIGNOFF
            + "\nClaude-Session: https://claude.ai/code/session_abc\n",
        )
        code, err = run_hook(repo)
        assert code == 2, err
        assert "Claude-Session" in err
        assert "leaks session" in err
        assert "Signed-off-by trailer" not in err


def test_claude_session_is_reported_even_where_nobody_signs_off() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp, base_signed=False)
        commit(repo, "feat: no dco repo\n\nclaude-session: https://example.com/x\n")
        code, err = run_hook(repo)
        assert code == 2, err
        assert "Claude-Session" in err
        assert "Signed-off-by trailer" not in err


def test_assisted_by_claude_is_allowed() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        commit(
            repo,
            "feat: names the model\n\n"
            "Assisted-By: Claude <noreply@anthropic.com>\n" + SIGNOFF + "\n",
        )
        code, err = run_hook(repo)
        assert code == 0, err
        assert err == ""


def test_assisted_by_other_model_is_allowed() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        commit(
            repo, "feat: other model\n\n" + SIGNOFF + "\nAssisted-by: GPT-5 <noreply@openai.com>\n"
        )
        code, err = run_hook(repo)
        assert code == 0, err
        assert err == ""


def test_all_defects_reported_together() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        commit(repo, "feat: unsigned\n")
        commit(repo, "feat: session\n\n" + SIGNOFF + "\nClaude-Session: https://x/y\n")
        commit(repo, "feat: model\n\n" + CLAUDE + SIGNOFF + "\n")
        code, err = run_hook(repo)
        assert code == 2, err
        for needle in ("unsigned", "session", "Signed-off-by", "Claude-Session"):
            assert needle in err, needle
        assert "feat: model" not in err
        assert "Assisted-by" not in err


def test_on_integration_branch_is_silent() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        git(repo, "checkout", "--quiet", "main")
        code, err = run_hook(repo)
        assert code == 0, err


FOREIGN: Final[str] = "Someone Else <else@example.org>"


def test_foreign_commits_are_not_judged() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        commit(repo, "feat: theirs unsigned\n", author=FOREIGN)
        commit(
            repo,
            "feat: theirs session\n\n" + SIGNOFF + "\nClaude-Session: https://x/y\n",
            author=FOREIGN,
        )
        commit(repo, "feat: theirs model\n\n" + CLAUDE + SIGNOFF + "\n", author=FOREIGN)
        code, err = run_hook(repo)
        assert code == 0, err
        assert err == ""


def test_own_defect_reported_next_to_clean_foreign_commit() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        commit(repo, "feat: theirs\n\n" + SIGNOFF + "\n", author=FOREIGN)
        commit(repo, "feat: mine\n\nClaude-Session: https://x/mine\n" + SIGNOFF + "\n")
        code, err = run_hook(repo)
        assert code == 2, err
        assert "feat: mine" in err
        assert "feat: theirs" not in err


def test_author_match_ignores_case() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        commit(
            repo,
            "feat: shouty\n\nClaude-Session: https://x/y\n" + SIGNOFF + "\n",
            author="Test User <TEST@Example.com>",
        )
        code, err = run_hook(repo)
        assert code == 2, err


def test_without_configured_identity_every_commit_is_judged() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        git(repo, "config", "--unset", "user.email")
        commit(
            repo,
            "feat: theirs session\n\n" + SIGNOFF + "\nClaude-Session: https://x/y\n",
            author=FOREIGN,
        )
        code, err = run_hook(repo)
        assert code == 2, err
        assert "Claude-Session" in err


def recipe_from(err: str) -> str:
    lines = [line for line in err.splitlines() if line.startswith("git rebase ")]
    assert len(lines) == 1, err
    return lines[0]


# A heredoc handed to a shell is a command being run, not a message.
HEREDOC_SHELL: Final[str] = """bash <<'EOF'
git push origin feature
EOF"""
# A body line may itself open with a guarded verb; the heredoc is still a
# message being written, not a command being run.
HEREDOC_VERB_FIRST: Final[str] = """git commit --amend -F - <<'EOF'
git push is refused while a trailer is wrong.
EOF"""


def test_pre_tool_use_blocks_publishing_with_defects() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        commit(repo, "feat: leaks\n\n" + SIGNOFF + "\nClaude-Session: https://x/y\n")
        for cmd in (
            "git push origin feature",
            "git push --force-with-lease",
            "git send-email --to=list@example.org HEAD~1",
            "git send-email --dry-run outgoing/",
            "git send-pack origin HEAD",
            "git imap-send < outgoing.mbox",
            "git -C /repo push origin feature",
            "git --work-tree /srv/app --git-dir /srv/bare push origin feature",
            "git --namespace foo send-email --to=list@example.org HEAD~1",
            "git --attr-source HEAD push",
            "git --config-env x.y=E push",
            "git --exec-path=/opt/libexec push",
            "git subtree push --prefix=vendor origin main",
            "git svn dcommit",
            "git svn set-tree HEAD",
            "git p4 submit",
            "bash -c 'git push origin feature'",
            'git "push" origin feature',
            HEREDOC_SHELL,
            'out="$(git push origin feature)"',
            'echo "$(gh stack submit)"',
            "ash -c 'git push origin feature'",
            "git commit --amend -m 'docs: git send-email' && git push origin feature",
            'if [ -n "$x" ]; then git push origin feature; fi',
            "sudo -u ci git push origin feature",
            "timeout 60 git push origin feature",
            "env GIT_TRACE=1 git send-email --to=list@example.org HEAD~1",
            "git format-patch --stdout HEAD~1 | git send-email --to=list@example.org",
            "gh pr create --title x --body y",
            "gh pr ready 7",
            "gh pr merge 7 --squash",
        ):
            code, err = run_hook(repo, command=cmd, event="PreToolUse")
            assert code == 2, (cmd, err)
            assert "Claude-Session" in err, cmd


# A multi-paragraph commit message reaches the hook as the whole heredoc, body
# included, and this repository's own messages name the guarded commands.
HEREDOC_AMEND: Final[str] = """git commit --amend -F - <<'EOF'
feat(trailer-guard): block git send-email while defects remain

The guard denies git push until the trailers are repaired.
EOF"""


def test_pre_tool_use_lets_the_repair_through() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        commit(repo, "feat: leaks\n\n" + SIGNOFF + "\nClaude-Session: https://x/y\n")
        for cmd in (
            "git status",
            "git log --oneline",
            "git rebase -i HEAD~1",
            "git commit --amend --signoff",
            "gh pr view 7",
            "git commit --amend -m 'docs: block git send-email while defects remain'",
            "git log --oneline --grep=send-email",
            "git log --grep push",
            HEREDOC_AMEND,
            HEREDOC_VERB_FIRST,
            "git commit --amend -m 'git push is now guarded'",
            'gh pr edit 7 --body "git send-email is guarded"',
            "git --exec-path /opt/libexec push",
            "git lfs push origin feature",
            "git subtree add --prefix=vendor https://example.org/x.git main",
            "git svn rebase",
        ):
            code, err = run_hook(repo, command=cmd, event="PreToolUse")
            assert code == 0, (cmd, err)


def test_pre_tool_use_lets_patch_formatting_through() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        commit(repo, "feat: leaks\n\n" + SIGNOFF + "\nClaude-Session: https://x/y\n")
        for cmd in (
            "git format-patch origin/main",
            "git format-patch --stdout HEAD~3..HEAD",
            "git request-pull origin/main .",
        ):
            code, err = run_hook(repo, command=cmd, event="PreToolUse")
            assert code == 0, (cmd, err)


def test_pre_tool_use_allows_a_clean_push() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        commit(repo, "feat: clean\n\n" + CLAUDE + SIGNOFF + "\n")
        code, err = run_hook(repo, command="git push origin feature", event="PreToolUse")
        assert code == 0, err
        assert err == ""


def test_recipe_rewrites_only_own_commits() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        commit(repo, "feat: theirs\n\nClaude-Session: https://x/theirs\n", author=FOREIGN)
        commit(repo, "feat: mine\n\n" + CLAUDE + "Claude-Session: https://x/mine\n")
        code, err = run_hook(repo)
        assert code == 2, err
        recipe = recipe_from(err)
        assert "test@example.com" in recipe
        done = subprocess.run(
            recipe, shell=True, cwd=repo, env=GIT_ENV, capture_output=True, text=True
        )
        assert done.returncode == 0, done.stderr
        log = subprocess.run(
            ["git", "-C", repo, "log", "--format=%x1e%an%x1f%B", "origin/main..HEAD"],
            env=GIT_ENV,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        records = [r.split("\x1f", 1) for r in log.split("\x1e") if r.strip()]
        by_author = {name.strip(): body for name, body in records}
        theirs = by_author["Someone Else"]
        assert "Claude-Session: https://x/theirs" in theirs
        assert "Signed-off-by" not in theirs
        mine = by_author["Test User"]
        assert "Claude-Session" not in mine
        assert "Assisted-By: Claude <noreply@anthropic.com>" in mine
        assert mine.count("Signed-off-by:") == 1
        code, err = run_hook(repo)
        assert code == 0, err


def test_recipe_without_identity_touches_every_commit() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        git(repo, "config", "--unset", "user.email")
        commit(repo, "feat: theirs\n\nClaude-Session: https://x/theirs\n", author=FOREIGN)
        code, err = run_hook(repo)
        assert code == 2, err
        assert "%ae" not in recipe_from(err)


def rev(repo: str, ref: str) -> str:
    return subprocess.run(
        ["git", "-C", repo, "rev-parse", ref],
        env=GIT_ENV,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def make_stack(tmp: str, lower: str = "feat: lower\n\n" + SIGNOFF + "\n") -> str:
    """make_repo, then part-1 with one commit and part-2 branched off its tip."""
    repo = make_repo(tmp)
    git(repo, "checkout", "--quiet", "-b", "part-1")
    commit(repo, lower)
    git(repo, "checkout", "--quiet", "-b", "part-2")
    return repo


LEAKY: Final[str] = "feat: lower leaks\n\n" + SIGNOFF + "\nClaude-Session: https://x/lower\n"


def test_stacked_branch_is_judged_from_its_parent() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_stack(tmp, lower=LEAKY)
        commit(repo, "feat: upper clean\n\n" + SIGNOFF + "\n")
        code, err = run_hook(repo)
        assert code == 0, err
        assert err == ""
        git(repo, "update-ref", "refs/remotes/origin/part-1", "part-1")
        code, err = run_hook(repo, command="git push origin part-2", event="PreToolUse")
        assert code == 0, err
        git(repo, "checkout", "--quiet", "part-1")
        code, err = run_hook(repo)
        assert code == 2, err
        assert "lower leaks" in err


def test_recipe_on_a_stack_leaves_the_parent_untouched() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_stack(tmp)
        commit(
            repo, "feat: upper\n\n" + CLAUDE + "Claude-Session: https://x/upper\n" + SIGNOFF + "\n"
        )
        parent = rev(repo, "part-1")
        code, err = run_hook(repo)
        assert code == 2, err
        assert "feat: lower" not in err
        recipe = recipe_from(err)
        assert parent in recipe
        done = subprocess.run(
            recipe, shell=True, cwd=repo, env=GIT_ENV, capture_output=True, text=True
        )
        assert done.returncode == 0, done.stderr
        assert rev(repo, "part-1") == parent
        assert rev(repo, "HEAD~1") == parent
        code, err = run_hook(repo)
        assert code == 0, err


def test_parent_tip_at_head_is_not_a_parent() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        commit(repo, "feat: leaks\n\n" + SIGNOFF + "\nClaude-Session: https://x/y\n")
        git(repo, "branch", "backup")
        code, err = run_hook(repo)
        assert code == 2, err
        assert "leaks" in err
        git(repo, "checkout", "--quiet", "-b", "part-2")
        code, err = run_hook(repo)
        assert code == 2, err


def test_nearest_parent_wins() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_stack(tmp, lower=LEAKY)
        commit(repo, "feat: mid leaks\n\n" + SIGNOFF + "\nClaude-Session: https://x/mid\n")
        git(repo, "branch", "wip")
        commit(repo, "feat: top\n\n" + SIGNOFF + "\n")
        code, err = run_hook(repo)
        assert code == 0, err


def test_detached_head_on_a_stack() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_stack(tmp, lower=LEAKY)
        commit(repo, "feat: upper clean\n\n" + SIGNOFF + "\n")
        git(repo, "checkout", "--quiet", "--detach")
        code, err = run_hook(repo)
        assert code == 0, err
        commit(repo, "feat: detached leaks\n\n" + SIGNOFF + "\nClaude-Session: https://x/d\n")
        code, err = run_hook(repo)
        assert code == 2, err
        assert "detached leaks" in err
        assert "lower leaks" not in err


def test_squash_merged_parent_stays_out_of_scope() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_stack(tmp, lower=LEAKY)
        commit(repo, "feat: upper clean\n\n" + SIGNOFF + "\n")
        git(repo, "checkout", "--quiet", "main")
        commit(repo, "feat: lower (#1)\n\n" + SIGNOFF + "\n")
        git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        git(repo, "checkout", "--quiet", "part-2")
        code, err = run_hook(repo)
        assert code == 0, err


def test_override_sets_the_base() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        commit(repo, "feat: leaks\n\n" + SIGNOFF + "\nClaude-Session: https://x/y\n")
        leaky = rev(repo, "HEAD")
        commit(repo, "feat: clean\n\n" + SIGNOFF + "\n")
        git(repo, "config", "branch.feature.trailerGuardBase", "no-such-ref")
        code, err = run_hook(repo)
        assert code == 2, err
        git(repo, "config", "branch.feature.trailerGuardBase", leaky)
        code, err = run_hook(repo)
        assert code == 0, err
        git(repo, "config", "branch.feature.trailerGuardBase", "feature")
        code, err = run_hook(repo)
        assert code == 0, err


def test_override_beats_the_nearest_parent() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_stack(tmp, lower=LEAKY)
        commit(repo, "feat: upper clean\n\n" + SIGNOFF + "\n")
        git(repo, "config", "branch.part-2.trailerGuardBase", "origin/main")
        code, err = run_hook(repo)
        assert code == 2, err
        assert "lower leaks" in err


STACK_PUBLISH: Final[tuple[str, ...]] = (
    "gh stack submit --auto --open",
    "gh stack sync",
    "gh stack push",
    "gh stack merge 7 --yes --merge",
    "gh stack link part-1 part-2",
)
STACK_LOCAL: Final[tuple[str, ...]] = (
    "gh stack rebase",
    "gh stack view",
    "gh stack add part-3",
    "gh stack checkout 3",
)


def test_pre_tool_use_blocks_stack_publishing_with_defects() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_stack(tmp)
        commit(repo, "feat: upper leaks\n\n" + SIGNOFF + "\nClaude-Session: https://x/y\n")
        for cmd in STACK_PUBLISH:
            code, err = run_hook(repo, command=cmd, event="PreToolUse")
            assert code == 2, (cmd, err)
            assert "the stack" in err, cmd
            assert rev(repo, "part-1") in recipe_from(err), cmd
        for cmd in STACK_LOCAL:
            code, err = run_hook(repo, command=cmd, event="PreToolUse")
            assert code == 0, (cmd, err)


def test_stack_publish_names_the_lower_layer_instead_of_rewriting_it() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_stack(tmp, lower=LEAKY)
        commit(repo, "feat: upper clean\n\n" + SIGNOFF + "\n")
        code, err = run_hook(repo, command="gh stack submit", event="PreToolUse")
        assert code == 2, err
        assert "`part-1`" in err
        assert "lower leaks" in err
        assert not [line for line in err.splitlines() if line.startswith("git rebase ")], err
        code, err = run_hook(repo, command="gh stack sync", event="PreToolUse")
        assert code == 2, err
        git(repo, "checkout", "--quiet", "part-1")
        code, err = run_hook(repo, command="gh stack sync", event="PreToolUse")
        assert code == 2, err
        assert rev(repo, "origin/main") in recipe_from(err)


def test_stack_publish_without_a_local_parent_hints_at_the_override() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        commit(repo, "feat: leaks\n\n" + SIGNOFF + "\nClaude-Session: https://x/y\n")
        code, err = run_hook(repo, command="gh stack submit", event="PreToolUse")
        assert code == 2, err
        assert "branch.feature.trailerGuardBase" in err
        code, err = run_hook(repo, command="git push", event="PreToolUse")
        assert code == 2, err
        assert "trailerGuardBase" not in err


def test_post_tool_use_fires_after_gh_stack_commands() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        commit(repo, "feat: leaks\n\n" + SIGNOFF + "\nClaude-Session: https://x/y\n")
        code, err = run_hook(repo, command="gh stack rebase")
        assert code == 2, err
        code, err = run_hook(repo, command="gh pr view 7")
        assert code == 0, err


def test_a_remote_tracking_ref_is_not_a_parent() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        commit(repo, "feat: leaks\n\n" + SIGNOFF + "\nClaude-Session: https://x/y\n")
        git(repo, "update-ref", "refs/remotes/origin/feature", "HEAD")
        commit(repo, "feat: clean\n\n" + SIGNOFF + "\n")
        code, err = run_hook(repo)
        assert code == 2, err
        assert "feat: leaks" in err


def test_a_parent_name_with_a_comma_is_reported_whole() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        git(repo, "branch", "--move", "feature", "feat/a,b")
        commit(repo, LEAKY)
        git(repo, "checkout", "--quiet", "-b", "part-2")
        commit(repo, "feat: upper clean\n\n" + SIGNOFF + "\n")
        code, err = run_hook(repo, command="gh stack submit", event="PreToolUse")
        assert code == 2, err
        assert "`feat/a,b`" in err


def test_push_blocks_a_lower_layer_that_is_on_no_remote() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_stack(tmp, lower=LEAKY)
        commit(repo, "feat: upper clean\n\n" + SIGNOFF + "\n")
        code, err = run_hook(repo, command="git push origin part-2", event="PreToolUse")
        assert code == 2, err
        assert "`part-1`" in err
        assert "lower leaks" in err
        assert not [line for line in err.splitlines() if line.startswith("git rebase ")], err
        code, err = run_hook(repo)
        assert code == 0, err
        git(repo, "update-ref", "refs/remotes/origin/part-1", "part-1")
        code, err = run_hook(repo, command="git push origin part-2", event="PreToolUse")
        assert code == 0, err


def test_commit_on_local_main_is_not_hidden_by_a_branch_above_it() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        git(repo, "checkout", "--quiet", "main")
        commit(repo, "feat: leaks on main\n\n" + SIGNOFF + "\nClaude-Session: https://x/y\n")
        git(repo, "checkout", "--quiet", "-b", "feature-above")
        commit(repo, "feat: clean\n\n" + SIGNOFF + "\n")
        code, err = run_hook(repo, command="git push origin feature-above", event="PreToolUse")
        assert code == 2, err
        assert "leaks on main" in err
        assert "`main`" in err


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok   {name}")
            except AssertionError as exc:
                failures += 1
                print(f"FAIL {name}: {exc}")
    sys.exit(1 if failures else 0)
