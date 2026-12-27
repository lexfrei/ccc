#!/usr/bin/env python3
"""Runnable check for trailer_guard.py. Run: python3 test_trailer_guard.py"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Final
from unittest import mock

import trailer_guard
from trailer_guard import Answer

HOOK: Final[Path] = Path(__file__).with_name("trailer_guard.py")

SIGNOFF: Final[str] = "Signed-off-by: Test User <test@example.com>"
CLAUDE: Final[str] = "Assisted-By: Claude <noreply@anthropic.com>\n"

# Hermetic git: no user config (no gpg signing, no hooks), no agent, fixed identity.
GIT_ENV: Final[dict[str, str]] = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "SSH_AUTH_SOCK": "",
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


def spawn(stdin: bytes, env: dict[str, str]) -> tuple[int, str]:
    done = subprocess.run([sys.executable, str(HOOK)], input=stdin, capture_output=True, env=env)
    assert done.stdout == b"", done.stdout
    return done.returncode, done.stderr.decode()


def run_raw(stdin: bytes, env: dict[str, str] = GIT_ENV) -> tuple[int, str]:
    """The hook as its own process, and again in this one, where coverage can follow it."""
    result = spawn(stdin, env)
    err = io.StringIO()
    with (
        mock.patch.dict(os.environ, env, clear=True),
        mock.patch("sys.stdin", io.TextIOWrapper(io.BytesIO(stdin), encoding="utf-8")),
        contextlib.redirect_stderr(err),
    ):
        code = trailer_guard.main()
    assert (code, err.getvalue()) == result, (code, err.getvalue(), result)
    return result


def run_hook(repo: str, command: str = "git commit", event: str = "PostToolUse") -> tuple[int, str]:
    payload = {
        "hook_event_name": event,
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "cwd": repo,
    }
    return run_raw(json.dumps(payload).encode())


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
        for unknown in ("no-such-ref", "feature@{99}", "HEAD~99", "HEAD:file.txt", "--all"):
            git(repo, "config", "branch.feature.trailerGuardBase", unknown)
            code, err = run_hook(repo)
            assert code == 2, (unknown, err)
            assert "feat: leaks" in err, (unknown, err)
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


def push_payload(**fields: object) -> bytes:
    """A push about to run, with the given payload fields replaced."""
    push: dict[str, object] = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "git push"},
    }
    return json.dumps({**push, **fields}).encode()


def assert_not_judged(result: tuple[int, str], problem: str, before: bool = True) -> None:
    code, err = result
    assert code == 2, result
    assert err.startswith(f"trailer-guard could not {problem}: "), err
    assert ("The command is refused" in err) == before, err
    assert ("were not checked" in err) != before, err
    assert "claude plugin disable trailer-guard@claude-code-companions" in err, err


def test_input_that_cannot_be_read_is_refused() -> None:
    for stdin in (
        b"",
        b" ",
        b"{",
        b"not json",
        b"{} trailing",
        b"\xff\xfe",
        b"[]",
        b"null",
        b'"text"',
        push_payload(tool_input=["git push"]),
        push_payload(tool_input={"command": None}),
        push_payload(tool_input={"command": 7}),
        push_payload(cwd=7),
        push_payload(cwd=[]),
        push_payload(cwd=False),
        push_payload(cwd="\0"),
        push_payload(cwd="\ud800"),
        b"[" * 200_000,
    ):
        assert_not_judged(run_raw(stdin), "read the hook input")


def test_a_missing_field_is_refused() -> None:
    fields = json.loads(push_payload(tool_input={"command": "ls"}))
    for name in ("tool_name", "hook_event_name", "tool_input"):
        for renamed in ({}, {name: None}, {name: 7}, {f"{name}_v2": fields[name]}):
            rest = {key: value for key, value in fields.items() if key != name}
            result = run_raw(json.dumps({**rest, **renamed}).encode())
            assert_not_judged(result, "read the hook input")
            assert f": {name} is missing" in result[1], result
    result = run_raw(push_payload(tool_input={"cmd": "ls"}))
    assert_not_judged(result, "read the hook input")
    assert "tool_input.command is missing" in result[1], result


def test_unreadable_input_after_the_command_is_reported() -> None:
    after: dict[str, object] = {"hook_event_name": "PostToolUse"}
    for stdin in (
        push_payload(**after, tool_input=["git push"]),
        push_payload(**after, tool_input={"command": 7}),
        push_payload(**after, cwd=7),
    ):
        assert_not_judged(run_raw(stdin), "read the hook input", before=False)


def test_a_payload_the_guard_has_no_interest_in_is_silent() -> None:
    for stdin in (
        push_payload(tool_name="Read", tool_input=["git push"], hook_event_name=None),
        push_payload(tool_input={"command": "ls"}, cwd=7),
    ):
        assert run_raw(stdin) == (0, ""), stdin


def test_an_unknown_event_is_refused() -> None:
    for event in ("", "pretooluse", "posttooluse", "PostToolUse ", "PreToolUseX"):
        result = run_raw(push_payload(hook_event_name=event, tool_input={"command": "ls"}))
        assert_not_judged(result, "read the hook input")
        assert "hook_event_name is missing or unknown" in result[1], result


def test_a_missing_cwd_means_the_current_directory() -> None:
    here = Path.cwd()
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        commit(repo, LEAKY)
        os.chdir(repo)
        try:
            for stdin in (push_payload(), push_payload(cwd=""), push_payload(cwd=None)):
                code, err = run_raw(stdin)
                assert code == 2, err
        finally:
            os.chdir(here)


def fake_git(tmp: str, body: str) -> dict[str, str]:
    """An environment whose git is a shell script; $GIT is the real one."""
    real = shutil.which("git")
    assert real is not None
    folder = Path(tmp) / "bin"
    folder.mkdir(exist_ok=True)
    script = folder / "git"
    script.write_text(f"#!/bin/sh\nGIT={shlex.quote(real)}\n{body}\n")
    script.chmod(0o755)
    return {**GIT_ENV, "PATH": f"{folder}{os.pathsep}{GIT_ENV['PATH']}"}


def test_a_failing_git_is_refused_only_for_a_judged_command() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        commit(repo, LEAKY)
        missing = {**GIT_ENV, "PATH": str(Path(tmp) / "none")}
        for env in (missing, fake_git(tmp, "exit 3")):
            assert_not_judged(run_raw(push_payload(cwd=repo), env), "inspect the repository")
            after = push_payload(cwd=repo, hook_event_name="PostToolUse")
            assert_not_judged(run_raw(after, env), "inspect the repository", before=False)
            for command in ("ls", "git status", "git commit --amend"):
                stdin = push_payload(cwd=repo, tool_input={"command": command})
                assert run_raw(stdin, env) == (0, ""), command


def test_every_git_call_that_fails_is_refused() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_stack(tmp, lower=LEAKY)
        commit(repo, "feat: upper clean\n\n" + SIGNOFF + "\n")
        git(repo, "config", "branch.part-2.trailerGuardBase", "part-1")
        for call in (
            "--show-toplevel",
            "HEAD^{commit}",
            "refs/remotes/origin/HEAD",
            "origin/main^{commit}",
            "merge-base",
            "--get",
            "user.email",
            "--first-parent",
            "refs/heads/",
            "refs/remotes/",
            "--format=%B",
            "part-1..HEAD",
        ):
            if call == "part-1..HEAD":
                call = f"{rev(repo, 'part-1')}..HEAD"
            breaks = f'[ "$arg" = {shlex.quote(call)} ] && {{ echo broken >&2; exit 128; }}'
            env = fake_git(tmp, f'for arg; do {breaks}; done; exec "$GIT" "$@"')
            result = run_raw(push_payload(cwd=repo), env)
            assert_not_judged(result, "inspect the repository")
            assert "failed: broken" in result[1], result


def test_a_git_that_hangs_is_refused() -> None:
    with (
        mock.patch("subprocess.run", side_effect=subprocess.TimeoutExpired("git", 10)),
        mock.patch("sys.stdin", io.TextIOWrapper(io.BytesIO(push_payload()))),
        contextlib.redirect_stderr(io.StringIO()) as err,
    ):
        assert_not_judged((trailer_guard.main(), err.getvalue()), "inspect the repository")


def test_a_place_with_nothing_to_judge_is_not_a_failure() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        assert run_raw(push_payload(cwd=tmp)) == (0, "")
        for name, *kind in (("empty",), ("bare", "--bare")):
            where = Path(tmp) / name
            where.mkdir()
            git(str(where), "init", "--quiet", *kind)
            assert run_raw(push_payload(cwd=str(where))) == (0, ""), name
        repo = make_repo(tmp)
        commit(repo, LEAKY)
        git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/gone")
        assert run_raw(push_payload(cwd=repo)) == (0, "")


def test_the_push_hook_blocks_when_it_fails_itself() -> None:
    config = json.loads(HOOK.parents[1].joinpath("hooks", "hooks.json").read_text())
    (before,) = config["hooks"]["PreToolUse"]
    assert [hook["onFailure"] for hook in before["hooks"]] == ["block"]


def test_a_nul_byte_does_not_disturb_the_matching() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        commit(repo, LEAKY)
        for command in (
            "echo \x005\x00; git push",
            "bash -c 'a \x003\x00 b' && git push",
            "git pu\x00sh",
        ):
            code, err = run_hook(repo, command=command, event="PreToolUse")
            assert code == 2, (command, err)
            assert "blocked this command" in err, (command, err)


def test_output_that_is_not_plain_text_is_still_judged() -> None:
    posix = {**GIT_ENV, "LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"}
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        commit(repo, LEAKY)
        show = ["git", "-C", repo, "cat-file", "commit", "HEAD"]
        raw = subprocess.run(show, env=GIT_ENV, capture_output=True, check=True).stdout
        store = ["git", "-C", repo, "hash-object", "-t", "commit", "-w", "--stdin"]
        done = subprocess.run(
            store, input=raw + b"\xff\xfe\n", env=GIT_ENV, capture_output=True, check=True
        )
        git(repo, "reset", "--quiet", "--hard", done.stdout.decode().strip())
        code, err = run_raw(push_payload(cwd=repo))
        assert code == 2, err
        assert "blocked this command" in err, err

    with tempfile.TemporaryDirectory(suffix="-кофе") as tmp:
        repo = make_stack(tmp, lower=LEAKY.replace("lower", "нижний"))
        git(repo, "branch", "--move", "part-1", "часть")
        git(repo, "branch", "--move", "part-2", "верх")
        commit(repo, LEAKY.replace("lower", "верхний"))
        for env in (GIT_ENV, posix):
            code, err = spawn(push_payload(cwd=repo), env)
            assert code == 2, err
            assert "blocked this command" in err, err
            assert "below this branch" in err, err


def test_the_integration_branch_is_found_under_its_other_names() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        base = rev(repo, "origin/main")
        commit(repo, LEAKY)
        git(repo, "update-ref", "-d", "refs/remotes/origin/main")
        assert run_hook(repo) == (0, "")
        git(repo, "update-ref", "refs/remotes/origin/master", base)
        code, err = run_hook(repo)
        assert code == 2, err
        git(repo, "update-ref", "-d", "refs/remotes/origin/master")
        git(repo, "update-ref", "refs/remotes/origin/trunk", base)
        git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
        code, err = run_hook(repo)
        assert code == 2, err
        assert base in recipe_from(err)


def test_override_works_without_an_integration_branch() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        base = rev(repo, "origin/main")
        commit(repo, LEAKY)
        git(repo, "update-ref", "-d", "refs/remotes/origin/main")
        git(repo, "config", "branch.feature.trailerGuardBase", base)
        code, err = run_hook(repo)
        assert code == 2, err
        assert base in recipe_from(err)


def test_override_keeps_the_layers_beneath_it_attributed() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_stack(tmp, lower=LEAKY)
        commit(repo, "feat: mid leaks\n\n" + SIGNOFF + "\nClaude-Session: https://x/mid\n")
        middle = rev(repo, "HEAD")
        commit(repo, "feat: upper clean\n\n" + SIGNOFF + "\n")
        git(repo, "config", "branch.part-2.trailerGuardBase", middle)
        code, err = run_hook(repo, command="gh stack submit", event="PreToolUse")
        assert code == 2, err
        middle_report, lower_report = err.split("\n\n")[1:]
        assert f"belongs to `{middle}`" in middle_report
        assert "feat: mid leaks" in middle_report
        assert "belongs to `part-1`" in lower_report
        assert "feat: lower leaks" in lower_report


def test_a_lower_commit_with_both_defects_is_listed_once() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_stack(tmp, lower="feat: lower\n\nClaude-Session: https://x/lower\n")
        git(repo, "branch", "twin", "part-1")
        commit(repo, "feat: upper clean\n\n" + SIGNOFF + "\n")
        code, err = run_hook(repo, command="gh stack push", event="PreToolUse")
        assert code == 2, err
        assert "1 defective commit below this branch belongs to `part-1, twin`" in err
        assert "feat: lower (no Signed-off-by; Claude-Session line)" in err


def test_a_clean_stack_publishes() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_stack(tmp)
        commit(repo, "feat: upper clean\n\n" + SIGNOFF + "\n")
        assert run_hook(repo, command="gh stack submit", event="PreToolUse") == (0, "")


def test_the_hint_on_a_detached_head_has_a_placeholder() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        commit(repo, LEAKY)
        git(repo, "checkout", "--quiet", "--detach")
        git(repo, "branch", "--delete", "--force", "feature")
        code, err = run_hook(repo, command="gh stack submit", event="PreToolUse")
        assert code == 2, err
        assert "branch.<branch>.trailerGuardBase" in err


def test_only_a_trailer_line_counts() -> None:
    session = "Claude-Session: https://x/y"
    for message, code in (
        (f"feat: a\n\nReject the Claude-Session line.\n\n{SIGNOFF}\n", 0),
        (f"feat: drop claude-session lines\n\n{SIGNOFF}\n", 0),
        ("feat: a\n\nExplain the Signed-off-by rule.\n", 2),
        ("feat: a\n\nSee Signed-off-by: Test User <test@example.com> below.\n", 2),
        ("feat: a\n\nSigned-off-by: lines are required.\n", 2),
        (f"feat: a\n\n{SIGNOFF.lower()}\n", 0),
        (f"feat: a\n\n{SIGNOFF}\n\nChange-Id: I1\n", 0),
        (f"feat: a\n\n{session}\n\n{SIGNOFF}\n", 2),
        (f"feat: a\n\n{SIGNOFF}\n{session.upper()}\n", 2),
        (f"feat: a\n\n{SIGNOFF}\nClaude-Session : https://x/y\n", 2),
    ):
        with tempfile.TemporaryDirectory() as tmp:
            repo = make_repo(tmp)
            commit(repo, message)
            result = run_hook(repo, command="git push", event="PreToolUse")
            assert result[0] == code, (message, result)


def test_a_base_that_only_mentions_signoffs_does_not_require_them() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp, base_signed=False)
        git(repo, "commit", "--quiet", "--amend", "--message", "docs: drop Signed-off-by")
        git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        commit(repo, "feat: unsigned\n")
        assert run_hook(repo) == (0, "")


def message_after_repair(
    message: str, email: str = "test@example.com", config: dict[str, str] | None = None
) -> str:
    """The message once the printed recipe has run; the hook has to be content with it."""
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        git(repo, "config", "user.email", email)
        commit(repo, message, author=f"Test User <{email.swapcase()}>")
        for name, value in (config or {}).items():
            git(repo, "config", name, value)
        code, err = run_hook(repo)
        assert code == 2, (message, err)
        recipe = recipe_from(err)
        done = subprocess.run(recipe, shell=True, cwd=repo, env=GIT_ENV, capture_output=True)
        assert done.returncode == 0, (recipe, done.stderr)
        code, err = run_hook(repo)
        assert code == 0, (message, err)
        show = ["git", "-C", repo, "log", "-1", "--encoding=UTF-8", "--format=%B"]
        shown = subprocess.run(show, env=GIT_ENV, capture_output=True, check=True)
        return shown.stdout.decode().strip()


def test_the_recipe_repairs_whatever_the_guard_reports() -> None:
    session = "Claude-Session: https://x/y"
    other = "Signed-off-by: Someone Else <else@example.org>"
    for message, repaired in (
        ("feat: a", f"feat: a\n\n{SIGNOFF}"),
        ("feat: a\n\ntext\n---\nmore", f"feat: a\n\ntext\n---\nmore\n\n{SIGNOFF}"),
        (f"feat: a\n\n{SIGNOFF}\n{session.lower()}", f"feat: a\n\n{SIGNOFF}"),
        (f"feat: a\n\n{session}\n\n{SIGNOFF}", f"feat: a\n\n{SIGNOFF}"),
        (
            f"feat: a\n\n{SIGNOFF}\nReviewed-by: R <r@example.org>\n{session}",
            f"feat: a\n\nReviewed-by: R <r@example.org>\n{SIGNOFF}",
        ),
        (f"feat: a\n\n{SIGNOFF}\n{SIGNOFF}\n{session}", f"feat: a\n\n{SIGNOFF}"),
        *(
            (f"feat: a\n\n{variant}\n{session}", f"feat: a\n\n{SIGNOFF}")
            for variant in (
                SIGNOFF.replace(":", " :"),
                SIGNOFF.replace(": ", ":"),
                SIGNOFF.replace(": ", ":  "),
                SIGNOFF.replace("Test User", "T. User"),
                SIGNOFF + "  ",
            )
        ),
        (f"feat: a\n\ntext\r{session}\rmore", f"feat: a\n\ntext\nmore\n\n{SIGNOFF}"),
        (f"feat: a\n\ntext\n\x0c{session}", f"feat: a\n\ntext\n\n{SIGNOFF}"),
        (f"feat: a\r\n\r\nb\r\nc\r\n\r\n{session}\r", f"feat: a\n\nb\nc\n\n{SIGNOFF}"),
        (f"feat: a\n\n{other}\n{session}", f"feat: a\n\n{other}\n{SIGNOFF}"),
        (
            f"feat: a\n\nReviewed-by: R <r@example.org>\nClaude-Session:\n https://x/y\n{SIGNOFF}",
            f"feat: a\n\nReviewed-by: R <r@example.org>\n{SIGNOFF}",
        ),
        (
            f"feat: a\n\nNo Claude-Session here, $HOME `id` \"q\" 'q' \\t é.\n\n{session}",
            f"feat: a\n\nNo Claude-Session here, $HOME `id` \"q\" 'q' \\t é.\n\n{SIGNOFF}",
        ),
    ):
        assert message_after_repair(message + "\n") == repaired, message


def test_the_recipe_does_not_depend_on_the_configuration() -> None:
    alias = {
        "trailer.sign.key": "Signed-off-by: ",
        "trailer.sign.ifmissing": "add",
        "trailer.sign.ifexists": "doNothing",
        "trailer.sign.command": "echo 'Test User <test@example.com>'",
    }
    for config in (
        {"trailer.separators": "=:"},
        {"i18n.logOutputEncoding": "ISO-8859-1"},
        {"i18n.commitEncoding": "ISO-8859-1"},
        {"commit.cleanup": "strip"},
        alias,
    ):
        repaired = message_after_repair("feat: é\n\n#1 is fixed\ntext\n", config=config)
        assert repaired == f"feat: é\n\n#1 is fixed\ntext\n\n{SIGNOFF}", config


def test_shown_signatures_stay_out_of_the_repaired_message() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        commit(repo, LEAKY)
        # Run without the rebase, which would put the real git first on PATH.
        step = shlex.split(recipe_from(run_hook(repo)[1]))[-1]
        env = fake_git(tmp, SHOWS_SIGNATURES)
        subprocess.run(step, shell=True, cwd=repo, env=env, capture_output=True, check=True)
        show = ["git", "-C", repo, "log", "-1", "--format=%B"]
        shown = subprocess.run(show, env=GIT_ENV, capture_output=True, text=True, check=True)
        assert shown.stdout.strip() == f"feat: lower leaks\n\n{SIGNOFF}"


def test_the_recipe_goes_through_a_commit_without_changes() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        git(repo, "commit", "--quiet", "--allow-empty", "--message", "chore: trigger")
        code, err = run_hook(repo)
        assert code == 2, err
        done = subprocess.run(
            recipe_from(err), shell=True, cwd=repo, env=GIT_ENV, capture_output=True, text=True
        )
        assert done.returncode == 0, done.stderr
        assert run_hook(repo) == (0, "")


def test_the_recipe_survives_shell_characters_in_the_address() -> None:
    session = "Claude-Session: https://x/y"
    for email in ("o'brien@example.com", "a$b@example.com", "a`b`@example.com"):
        repaired = message_after_repair(f"feat: a\n\n{session}\n", email=email)
        assert repaired == f"feat: a\n\n{SIGNOFF}", email


def test_control_bytes_in_a_message_hide_nothing() -> None:
    session = "Claude-Session: https://x/y\n"
    for message in (
        f"feat: body\n\n{SIGNOFF}\n\x1e\n{session}",
        f"feat: body\n\n{SIGNOFF}\n\x1f\x1f\n{session}",
        f"feat: split \x1f subject\n\n{SIGNOFF}\n{session}",
        f"feat: body\n\ntext\r{session}{SIGNOFF}\n",
    ):
        with tempfile.TemporaryDirectory() as tmp:
            repo = make_repo(tmp)
            commit(repo, message)
            commit(repo, f"feat: clean\n\n{SIGNOFF}\n")
            code, err = run_hook(repo, command="git push", event="PreToolUse")
            assert code == 2, (message, err)
            assert "1 commit carries a Claude-Session line" in err, (message, err)


def test_every_control_byte_ends_a_line() -> None:
    codes = [code for code in (*range(1, 32), 127) if chr(code) not in "\t\n"]
    for code in codes:
        assert trailer_guard.SESSION_RE.search(f"text{chr(code)}Claude-Session: x"), code
    assert not trailer_guard.SESSION_RE.search("text\tClaude-Session: x")
    message = "feat: a\n\n" + "".join(f"t{c}{chr(c)}Claude-Session: https://x\n" for c in codes)
    lines = "\n".join(f"t{code}" for code in codes)
    assert message_after_repair(message) == f"feat: a\n\n{lines}\n\n{SIGNOFF}"


# What `log.showSignature` does to a signed commit, without needing a key.
SHOWS_SIGNATURES: Final[str] = (
    'case " $* " in *" --no-show-signature "*) ;; *" log "*) echo "Good signature";; esac\n'
    'exec "$GIT" "$@"'
)


def sign_commits(repo: str, tmp: str) -> None:
    """Sign what this repository commits with a key that lives in tmp."""
    key = Path(tmp) / "key"
    keygen = ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "", "-f", str(key)]
    subprocess.run(keygen, check=True, capture_output=True)
    allowed = Path(tmp) / "allowed"
    allowed.write_text(f"test@example.com {key.with_suffix('.pub').read_text()}")
    for name, value in (
        ("gpg.format", "ssh"),
        ("user.signingkey", str(key)),
        ("gpg.ssh.allowedSignersFile", str(allowed)),
        ("commit.gpgsign", "true"),
    ):
        git(repo, "config", name, value)


def test_the_user_configuration_does_not_change_the_answer() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_stack(tmp, lower="feat: нижний\n")
        sign_commits(repo, tmp)
        commit(repo, "feat: upper é\n\nClaude-Session: https://x/y\n")
        commands = (
            ("git commit --amend", "PostToolUse"),
            ("git push", "PreToolUse"),
            ("gh stack submit", "PreToolUse"),
        )
        plain = [run_hook(repo, command=command, event=event) for command, event in commands]
        assert [code for code, _ in plain] == [2, 2, 2], plain
        for _, err in plain:
            assert "1 commit carries a Claude-Session line on this branch" in err, err
            assert rev(repo, "part-1") in recipe_from(err), err
        for name, value in (
            ("log.showSignature", "true"),
            ("i18n.logOutputEncoding", "UTF-16"),
            ("i18n.logOutputEncoding", "ISO-8859-5"),
            ("i18n.commitEncoding", "KOI8-R"),
            ("log.decorate", "full"),
            ("format.pretty", "fuller"),
            ("color.ui", "always"),
            ("log.date", "iso"),
            ("core.pager", "false"),
        ):
            git(repo, "config", name, value)
            changed = [run_hook(repo, command=command, event=event) for command, event in commands]
            assert changed == plain, (name, value, changed)
            git(repo, "config", "--unset", name)


def test_a_ref_without_a_name_is_skipped() -> None:
    with mock.patch.object(trailer_guard, "git", return_value="\nnameless"):
        assert trailer_guard.local_tips(".") == {}


def test_quoting_decides_what_counts_as_run() -> None:
    assert_refused('echo "`git push origin x`"', "bash <<EOF\ngit push")
    assert_passes(
        "",
        "echo '' git push",
        "echo '$(git push origin x)'",
        "cat <<EOF\ngit push\nEOF",
        "bash -c 'ls -la'",
    )


def test_asking_for_help_is_not_running() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        commit(repo, LEAKY)
        for cmd in (
            "git push --help",
            "git push -h",
            "git -C . subtree push --help",
            "gh pr create --help",
            "gh stack submit -h",
            "(git push -h)",
            "git push --help>help.txt",
        ):
            assert run_hook(repo, command=cmd, event="PreToolUse") == (0, ""), cmd
        for cmd in ("git commit --help", "git rebase -h", "gh stack rebase --help"):
            assert run_hook(repo, command=cmd) == (0, ""), cmd
        for cmd in (
            "git push --push-option --help origin feature",
            "git push -o -h origin feature",
            "gh pr create --title --help",
            "gh stack push --remote -h",
            "git push --helpful",
            "git push -hx",
            'git push --help "$(git push origin feature)"',
            'echo --help "$(git push origin feature)"',
            "git push --help; git push",
            "git push <<X\nfoo\nX --help",
            'eval git push "-o " --help',
            "eval git push '' --help",
            'git push "  --help $(true)" origin feature',
            "bash <<X\ngit push\n --help\nX",
            "bash -c 'git push origin feature' --help",
            "sudo -h host git push",
        ):
            code, err = run_hook(repo, command=cmd, event="PreToolUse")
            assert code == 2, (cmd, err)


def publishing(command: str) -> Answer:
    return trailer_guard.invokes(command, trailer_guard.PUBLISHING)[0]


def assert_refused(*commands: str) -> None:
    for command in commands:
        assert publishing(command) is not Answer.NO, command


def assert_passes(*commands: str) -> None:
    for command in commands:
        assert publishing(command) is Answer.NO, command


def test_a_command_is_read_into_simple_commands() -> None:
    command = "x=1 cat <<A 2>&1 'b; c' $(d \"e $f\") # g\nh $(i)\nA\nif ! j; then k*; fi"
    commands, doubts = trailer_guard.read_command(command)
    assert doubts == []
    assert [[word.text for word in words] for words in commands] == [
        ["d", "e \0"],
        ["x=1", "cat", "b; c", "\0"],
        ["i"],
        ["if", "!", "j"],
        ["then", "k*"],
        ["fi"],
    ]
    assert commands[4][1].open and not commands[0][1].open


def test_a_here_string_has_no_body() -> None:
    assert_refused(
        "cat <<<x\ngit push",
        "cat <<<'x'\ngit push\nx",
        "bash <<<'git push'",
    )


def test_a_heredoc_ends_where_the_shell_ends_it() -> None:
    assert_refused(
        "{ a[1<<2]=5; }; echo 'git push x'",
        "a[1<<2]=5; echo 'git push x'",
        "cat <<X\nX\ngit push",
        "cat <<X\nX\ngit push\nX",
        "cat <<X\nX y\ncat <<Z\nX\ngit push\nZ",
        "cat <<-X\n\ta\n\tX\ngit push",
        "cat <<\\X\na\nX\ngit push",
        "cat <<A <<B\nB\nA\nB\ngit push",
        "(cat <<X\na\nX\n); git push",
        "cat <<X; (echo\na\nX\ngit push)",
        "echo a#b <<x\na\nx\ngit push",
        "echo \"$(cat <<'X'\na\nX)\"; git push",
        "cat \\<<x\ngit push\nx",
        "cat <<$'X'\nX\ngit push",
        'cat <<$"X"\nX\ngit push',
        "cat <<${a b}\n${a b}\ngit push",
        "cat <<$(a)\n$(a)\ngit push",
        "a[1<<2]=5\ngit push",
        "echo a[1<<X]\n$(git push)\nX",
        "echo { a[1<<X]\n$(git push)\nX",
    )
    assert_passes(
        "cat <<-X\n\tgit push\n\tX",
        "cat <<'X'\ngit push\nX",
        'cat << "X"\ngit push\nX\nls',
        "cat <<\\X\ngit push\nX",
        "cat <<X\nX y\ngit push\nX",
        "cat <<X\nX \ngit push\nX",
    )


def test_only_the_substitutions_of_a_heredoc_body_are_code() -> None:
    assert_refused(
        "cat <<X\n$(git push)\nX",
        "cat <<X\ndon't `git push` won't\nX",
        "cat <<X\n\\\\$(git push)\nX",
        "cat <<X\na\n  X\n\\\\`git push`\nX",
        'cat <<X\n$(git "push")\nX',
        'cat <<X\n$(git -c a="b c" push)\nX',
        "bash -c \"$(cat <<'X'\ngit push\nX\n)\"",
    )
    assert_passes(
        "cat <<'X'\n$(git push)\nX",
        "cat <<X\n\\$(git push) \\`git push\\`\nX",
        "cat <<X\n\\\\\\$(git push)\nX",
        "cat <<X\n$(true)\ngit push\nX",
    )


def test_git_named_past_the_path_is_refused() -> None:
    assert_refused(
        "command -p git push",
        "/usr/bin/git push",
        "hash -p /usr/bin/git g; g push",
        "PATH=/usr/bin git push",
        "env -i git push",
    )


def test_a_value_the_shell_or_git_evaluates_is_a_doubt() -> None:
    code = "'a[$(git push)]'"
    assert_refused(
        *(f"{name}={code}" for name in ("SECONDS", "RANDOM", "SRANDOM", "HISTCMD", "OPTIND")),
        f"for RANDOM in {code}; do :; done",
        f"read SECONDS <<<{code}",
        f"export OPTIND={code}",
        f"x={code}; echo ${{!x}}",
        f"true & wait -n -p {code}",
        "jobs -x git push",
        "git grep -nO'git push' x",
        "IFS=0; git -C $? log push",
        "set -k; git log GIT_PAGER='git push'",
        "set -o keyword; git log GIT_PAGER='git push'",
        "LESSOPEN='|-git push' git help log",
        "git -c 'core.pager=git${IFS}push' log",
        "git -c include.path=/dev/stdin log <<<'[core] pager = git push'",
        "X='git push' git --config-env=core.pager=X log",
        "X='git push' git --config-env core.pager=X log",
        "GIT_CONFIG_GLOBAL=/dev/stdin git diff <<<'[diff] external = git push'",
        "gh repo clone o/r -- --upload-pack='git push'",
    )
    assert_passes(
        "SECONDS=0; echo git push",
        "GIT_OPTIONAL_LOCKS=0 git status; echo git push",
        "GIT_CONFIG_GLOBAL=/dev/null git log --grep 'git push'",
        "git -c credential.helper= -c core.pager=cat -c color.ui=never log --grep push",
        "set -euo pipefail; echo git push",
        "jobs; wait; echo git push",
    )


def test_an_option_behind_an_expansion_is_a_doubt() -> None:
    code = "'a[$(git push)]'"
    assert_refused(
        f"x=-v; test $x {code}",
        f'x=-v; [ "$x" {code} ]',
        f"x=v; printf -$x {code} y",
        f"test {{-v,{code}}}",
        f"printf -{{v,}} {code}",
        f"x={code}; export $x=1",
        "x=-x; jobs $x git push",
        f'set -- -v {code}; test "$@"',
        f'set -- a -v {code}; test "a${{@}}"',
        f'test "$x" "$y" {code}',
        "set -- 1 '--upload-pack=git push'; git fetch --depth=\"$@\"",
        "set -- a --config-env=core.pager=X; X='git push' git -c user.name=\"$@\" log",
        "x='--upload-pack=git push'; git fetch \"$x\"",
        "x='1 --upload-pack=git${IFS}push'; git fetch --depth=$x",
        "x='--exec=git push'; git rebase \"$x\" main",
        "x=config-env=core.pager=Y; Y='git push' git \"--$x\" log",
        "x='core.pager=git push'; git -c \"$x\" log",
        "x=--; gh repo clone o/r \"$x\" -u 'git push'",
    )
    assert_passes(
        'git log --grep="$x"; test a = "a$x"; echo git push',
        '[ "$x" = "$y" ] && [ -n "$x" ] && [ ! "$x" ] && [ $? -eq 0 ] && echo git push',
        'git commit --message "$(cat a) git push"; git log $x "$y" git push',
        "echo $x git push",
        "git log --format='{push}' main..$x",
    )


def test_no_argument_goes_unread() -> None:
    assert_refused(
        "cat <<true && (\ntrue\necho hi\n)\ngit push\ntrue",
        "cat <<true $(echo\ntrue\n)\ngit push\ntrue",
        "git rebase {\"-x\",'git push'} main",
        "git rebase {'--exec=git push',main}",
        "git grep {'-Ogit push',x}",
        "git grep -h -O'git push' x",
        "git ls-remote -h --upload-pack='git push' .",
        "git ls-remote --u='git push' .",
        "x='a -Ogit${IFS}push'; git grep -e b$x",
        "git config --comment push.default core.editor 'git push'",
        "git config --file push.default core.editor 'git push'",
        ': "${GIT_EDITOR:=git push}"; git commit --amend',
        ": ${PAGER='git push'}; git log",
        "gh gist clone x -- --upload-pack='git push'",
        "gh pr --base main create --fill",
        "gh pr --title x create",
        "gh stack --remote origin push",
        "gh --title x pr create",
    )
    assert_passes(
        "cat <<X && (\ngit push\nX\nls)",
        "(cat <<X)\ngit push\nX",
        "git push --help",
        "echo {} git push",
        "echo ${x:-a} ${x:=b} git push",
        "gh pr --repo a/b view # gh pr create",
        "git config --global --add user.name 'git push'",
        "git fetch --prune --depth 1 origin; git pull --ff-only; echo git push",
        "git grep -nE --cached 'git push' -- '*.py'",
        "git ls-remote --heads origin push",
        "git rebase --onto main a push; git rebase --continue; git rebase -i --autosquash main",
        "sort -t, -k2 --unique push; git status",
        "gh repo clone a/push git",
    )


def test_an_operand_in_an_expansion_may_be_code() -> None:
    assert_refused(
        *(f"echo ${{x{operator}<(git push)}}" for operator in (":-", "-", "=", "#", "%%", "/a/")),
        "x=${y:->(git push)}; echo",
        "git lfs clone --upload-pack='git push' . x",
        "git lfs clone -u 'git push' . x",
        "x=clone; git lfs $x -u 'git push' . x",
    )
    assert_passes(
        "echo ${x:-a, b.c;} ${x%%/*} ${x##*[a-z]} ${x//:/ | } ${x:+--a=b?} git push",
        "git lfs push origin $x",
        "git lfs ls-files --all push",
    )


def test_what_may_run_its_text_is_a_doubt() -> None:
    assert_refused(
        "cat <<X | bash\ngit push\nX",
        "cat <<'X' |& tee log | sh\ngit push\nX",
        "echo 'git push' |\n  bash",
        "{ echo 'git push'; } | bash",
        "for i in a; do echo 'git push'; done | bash",
        "echo 'git push' | { read -r x; bash; }",
        "echo 'git push' | if true; then bash; fi",
        "bash -c \"$(echo 'git push')\"",
        "eval \"$(printf '%s' \"$(echo 'git push')\")\"",
        "echo \"$(echo 'git push')\" | bash",
        "bash <<<\"$(echo 'git push')\"",
        'bash <<X\n$(echo "git push")\nX',
        ". /dev/stdin <<X\ngit push\nX",
        "if V=1 . /dev/stdin <<X; then ls; fi\ngit push\nX",
        "echo 'git push' | { true; . /dev/stdin; }",
        "trap 'git push' EXIT",
        "source <(echo 'git push')",
        "bash -c $'echo a # c\\n git push'",
        "bash <<X\n\\$(git push)\nX",
        'bash -c "git \\"push\\""',
        "bash -c \"bash -c 'git push'\"",
        "echo | bash -c 'git push'",
        "cat <<X || bash\ngit push\nX",
        "cat <<X; bash\ngit push\nX",
        "bash <<X\n# git push\nX",
        "bash <<'X'\necho 'git push'\nX",
        "echo 'git push' | cat <<X | bash\nX",
        "echo 'git push' & bash",
        "echo 'git push' | { x\"sh\"; }",
        "echo true | bash | { cat; }; echo 'git push'",
    )
    assert_passes(
        "bash -c 'ls'", "echo 'git push' | cat", "cat <<X; ls\ngit push\nX", "grep 'git push' . x"
    )


def test_an_unclosed_heredoc_is_no_reason_to_look_away() -> None:
    assert_refused("cat <<X\na\ngit push", "cat <<X\ngit push\\", "$(cat <<X)\ngit push\nX")
    assert_passes("cat <<X\na", "cat <<X")


def test_a_comment_is_not_code() -> None:
    assert_refused(
        "true # <<x\ngit push\nx",
        "true # don't\ngit push",
        "echo a#b; git push",
        "echo `true # a` && git push",
        "echo \\# && git push",
    )
    assert_refused(
        "echo \\ #b; git push",
        "echo \\;#x && git push",
        "echo a >(cat)#; git push",
        "echo >#a; git push",
        "echo $(true)#; git push",
        "echo ''#; git push",
        "[[ x =~ (#.*) ]] || git push",
        "[[ x == @(a|#) ]] || git push",
        "[[ x == !(a)#b ]] || git push",
    )
    assert_passes("ls # git push", "# it's\n# git push", "(ls # git push\nls)", "ls;# git push")


def test_arithmetic_is_not_code() -> None:
    assert_refused(
        "echo $(( 1 << 2 ))\ngit push",
        "echo $(( 1 <<\n2\n))\ngit push\n2",
        "echo $(( 1 << x\n))\ngit push\nx",
        "echo $(( (1) << (2) $(git push) ))",
        "((x = 1 << 2))\ngit push",
        "echo $[1<<2]\ngit push",
        "((git push) )",
        "$((git push) )",
        "$((git push",
    )
    assert_refused("echo $(( git push ))")
    assert_passes("echo $(( 1 + 2 )) 'git push'")


def test_the_code_of_a_substitution_is_judged_on_its_own() -> None:
    assert_refused(
        "git -C $(git rev-parse --show-toplevel) push",
        'git -C "$(git -C "a b" rev-parse --show-toplevel)" push',
        'echo "$(git -C "a b" push)"',
        'echo "a `git push` b"',
        "echo $(case a in a) cat <<x ;; esac\na\nx\n)\ngit push",
        'V="$(case a in a) true ;; esac) b" git push',
        'git commit -m "$(printf %s "check if case matters")" && git push',
        'git commit -m "$(printf %s "fix (case insensitive)")" && git push',
        'echo "$(case x in esac)"; git push',
    )
    assert_passes('git log "$(true) git push"', "echo '$(git push)'")


def test_a_parameter_expansion_is_one_word() -> None:
    assert_refused(
        "echo ${x/ #/a} ${x:-`true`} ${x:-${y:-'a}'}} && git push",
        'echo ${x:-"a b"} ${x:-$(( 1 << 2 ))} "${x:-it\'s}"; git push',
        "echo ${x:-$(git push)}",
        "git -C ${x:-a b} push",
    )
    assert_passes('echo "${x:-git push}"')


def test_quotes_end_where_the_shell_ends_them() -> None:
    assert_refused(
        'echo "a <<x\nb"\ngit push\nx',
        "echo don\\'t && git push && echo \\'",
        'Y=\\"a git push o \\"',
        "Y=\\'a git push o \\'",
        "echo $'it\\'s' && git push",
        "X=$'\\\\' git push '\\'",
        'echo $"a"; git push',
        "git p\\ush",
        "git $'push' x",
        'git $"push" x',
        'git push "" --help',
        "git ''push",
        'git """push"""',
        "git -C a\\ b push",
        "'/a b/'git push",
        "/usr/bin\\/git push",
        'git -C "a b"c push',
    )
    assert_passes('echo "a \\" git push \\" b"', "echo 'a \\' 'git push'")


def test_a_command_the_shell_cannot_parse_is_still_judged() -> None:
    assert_refused(
        "echo don't && git push",
        'git push\necho "a',
        "git push; echo `a",
        "git push; echo $'a",
        "git push; echo ${a",
        "git push; echo $(a",
    )


def test_an_option_of_git_takes_its_value() -> None:
    assert_passes(
        "git -c push status",
        "git --git-dir push status",
        "git --no-pager -p --bare log --grep push",
    )
    assert_refused("git --shallow-file log push", "git --some-option log push")


def test_a_command_nested_too_deeply_is_a_doubt() -> None:
    assert_refused("$(" * 5000 + "git push", "(" * 5000 + "git push")
    assert_passes("$(" * 5000)


def test_a_here_string_does_not_hide_a_push() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        commit(repo, LEAKY)
        code, err = run_hook(repo, command="cat <<<x\ngit push", event="PreToolUse")
        assert code == 2, err
        assert "blocked this command" in err, err


def test_a_continued_line_is_one_line() -> None:
    assert_refused(
        "git \\\\\npush",
        "git 'pu\\\nsh'",
        "cat <<X\na\\\nX\ngit push\nX",
        "git \\\npush origin x",
        "git -C /path \\\n  push",
        "git pu\\\nsh",
        'git "pu\\\nsh"',
        "echo ${x:-\\\n$(git \\\npush)}",
        "cat <<X\n$(git \\\npush)\nX",
        "cat <<\\\nX\na\nX\ngit push",
        "cat <<'X'\na\\\nX\ngit push",
        "cat <<X\na\\\\\nX\ngit push",
        "echo a \\\\\ngit push",
        "echo 'a\\\n'; git push",
        "true # a \\\ngit push",
        'echo "$\\\n(git push)"',
        "echo $\\\n'\\'' ; git push; #'",
        "cat <<\\\n-EOF\nx\nEOF\ngit push\n-EOF",
        "x='$(git push)'; echo \"$\\\n{x@P}\"",
        "git -C 5\\\n>x log push",
    )
    assert_passes(
        "git log \\\n  --grep push",
        "git log\\\n --grep pu\\\nsh --author='a'\\\n'b'",
        'git commit --message "one \\\ntwo\\\nthree git push"',
    )


def test_a_redirection_does_not_hide_the_verb() -> None:
    assert_refused(
        "git 2>/dev/null push",
        "git 2>&1 push",
        "git &>> log -C dir push",
        "git >|log push",
        "git </dev/null push",
        "git {fd}>log push",
        'git > "a b" push',
        "git >$(mktemp) 2>&1 push",
        "X=\x03 git push",
        "2>/dev/null git push",
        "git push 2>&1 | tail",
        "git push>log",
        "bash <<<'git push'",
        "bash <<<'' git push",
        "cat <(git push)",
        "true>log&git push",
        "git -C {1}>log push",
        "git -C 99999999999999999999>x push",
    )
    assert_passes("git log 2>/dev/null push", "git status >push", "git push 2>/dev/null --help")


def test_a_separator_in_quotes_separates_nothing() -> None:
    assert_refused(
        "\\;git push",
        "echo ${x:-'a; git push'}",
        "git --git-dir=\\;#x push",
        'git -c alias.x="a; b" push',
        "git -c alias.x='a\nb' push",
        "git -c alias.x=$'a | b' push",
        "bash -c 'true; git push'",
        "bash -c 'git push\ntrue'",
        "bash -c 'git push --help; git push'",
        "echo 'a; b'; git push",
    )
    assert_passes(
        "git commit -m 'a; git push'",
        'git commit -m "a\n\ngit push"',
        "git commit -m 'a; b' -m 'git push works'",
    )


def test_known_limits_stay_where_they_are() -> None:
    """Not the wanted answers: a change in any of them has to be a decision."""
    assert_passes("$g push", "bash publish.sh", "make release", "git p", 'gi"$x"t push')
    assert_refused("false && git push", "git push x --help", "bash -c 'echo git push'")


def test_a_doubt_matters_only_with_a_mention() -> None:
    for doubtful in (
        "x=`dirname \\`git {}\\``",
        'echo "`bash -c \\"git {}\\"`"',
        "eval 'cd . ; git' '{}'",
        'eval "git " {}',
        "eval $'git\\x20{}'",
        "eval $'\\147\\u0069\\U00000074\\t{}'",
        "echo {} | xargs git",
        "trap 'git {}' EXIT",
        "python3 - <<X\nrun('git', '{}')\nX",
        "time git {}",
        "nohup git {}",
        'f() {{ git "$@"; }}; f {}',
        "alias p='git {}'; p",
        "g=git; $g {}",
        "$(command -v git) {}",
        "$DIR/git {}",
        "{{git,{}}}",
        "[[ x ]] && git {}",
        "case a in a) git {};; esac",
        "((1)) && git {}",
        "git $x {}",
        "git -C $x {}",
        "git $x; echo {}",
        "git -c 'core.pager=a b' log; echo {}",
        "git -c alias.x='!git {}' x",
        "git rebase --exec 'git {}' main",
        "git rebase --exec='git {}' main",
        "git rebase -ix 'git {}' main",
        'git rebase --exec "git $x" main; echo {}',
        "git rebase $x; echo {}",
        "git config alias.x '!git {}'",
        "git config $x '!git {}'",
        "git config; echo {}",
        "awk 'BEGIN {{system(\"git {}\")}}'",
        'awk "$x"; echo git {}',
        "timeout 5 bash -c 'git {}'",
        "timeout -k 1 5 git {}",
        "env -i git {}",
        "env PAGER='git {}' git log",
        "command -v git {}",
        "$x=1 git {}",
        "for x do git {}; done",
        "for PAGER in 'git {}'; do git log; done",
        "read -r PAGER <<<'git {}'",
        "x='$(git {})'; echo ${{x@P}}",
        "i='a[$(git {})]'; echo $((i))",
        "i='a[$(git {})]'; echo ${{x:i}}",
        "i='a[$(git {})]'; echo ${{a[i]}}",
        "x='1 git {}'; env A=$x",
        "x='{} x'; git $x --help",
        "x='{} x'; gh pr -R $x view; git log",
        "git fetch 'ext::git {}'",
        "git fetch --upload-pack='git {}'",
        "git stash list; ./{}",
        "/x/bin/cat git {}",
        "GIT_EDITOR='git {}' git commit",
        "export PAGER='git {}'; git log",
        "export 'a[$(git {})]'",
        "printf -v 'a[$(git {})]' x",
        "[ -v 'a[$(git {})]' ]",
        "read 'a[$(git {})]'",
        "echo ${{x:-'git {}'}}",
        "echo $(( (1) )) git {}",
        "echo $[1] git {}",
        "echo a[1<<2] git {}",
        "echo git {})",
        "(ls) git {}",
        "echo > ; git {}",
        "{{ a; }} > 2>x git {}",
        "echo > > x git {}",
        "echo 'git {}",
        'echo "git {}',
        "echo $(git {}",
        "echo `git {}",
        "cat <<$x\ngit {}\n$x",
        "cat <<X\ngit {}",
        "cat <<X\ngit {} \\\nX\nX",
        "$(cat <<X)\ngit {}\nX",
    ):
        assert_refused(doubtful.format("push"))
        assert_passes(doubtful.format("status"))


def commands_in(text: str) -> list[str]:
    """The repair commands of a report or of the README, with something in every gap."""
    recipes = re.findall(r"^git rebase .*$", text, re.MULTILINE)
    named = re.findall(r"`((?:git (?:rebase|config|commit|switch)|gh stack rebase)\b[^`]*)`", text)
    return [re.sub(r"<[\w -]+>(?!\")", "main", command) for command in recipes + named]


def test_the_repair_is_always_let_through() -> None:
    """Even where a branch or an address has the words of a publishing command in it."""
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        address = "o'brien$x`y`+git+push@example.com"
        git(repo, "config", "user.email", address)
        for branch in ("git/push-part-1", "part-2"):
            git(repo, "checkout", "--quiet", "-b", branch)
            commit(repo, LEAKY, author=f"T <{address}>")
        _, stacked = run_hook(repo, command="gh stack submit", event="PreToolUse")
        git(repo, "branch", "--delete", "--force", "git/push-part-1")
        code, alone = run_hook(repo, command="gh stack submit", event="PreToolUse")
        assert code == 2, alone
        readme = (Path(__file__).parents[1] / "README.md").read_text(encoding="utf-8")
        for text, wanted in (
            (stacked, "git rebase "),
            (stacked, "gh stack rebase"),
            (alone, "git config branch."),
            (readme, "git config branch."),
            (readme, "git rebase "),
        ):
            commands = commands_in(text)
            assert any(command.startswith(wanted) for command in commands), (text, commands)
            for command in commands:
                command += " # git push"
                assert trailer_guard.mentions(command, trailer_guard.PUBLISHING)
                assert run_hook(repo, command=command, event="PreToolUse") == (0, ""), command


def test_what_is_modelled_raises_no_doubt() -> None:
    for command in (
        "(ls; cd x) 2>&1 | grep a$",
        'for i in $(ls) *.md; do test -f "$i" || break; done',
        "while true; do sleep 1; done & wait",
        'echo ${x:-a} ${#x} ${x%%#*} $((1 + 2)) $? "$@" $\'a b\' $"c"',
        "export A=1 B; /usr/bin/printf '%s' x{1,2} >&2",
        "git -C \"$x\" log --grep 'a b' && gh pr view 1",
        "diff <(ls) <(ls a) <<<x; [ a = b ]",
        "time -p timeout --foreground 5m env A=1 B=2 nohup ls",
        "command ls; exec 3>&1; env; awk -F'|' '{print $1}' x",
        "GIT_EDITOR=true GIT_AUTHOR_NAME='a b' git commit; GIT_CONFIG_GLOBAL=/dev/null git log",
        "git config --get x.y; git config -l; git config user.name 'a b'",
        "git -c user.name='a b' -C 'c d' log; gh -R a/b pr --repo c/d view",
        "git rebase --onto a b; git rebase -i x -x 'ls' --exec 'cd x' --exec='echo a'",
    ):
        reading = trailer_guard.read_command(command)
        for words in reading.commands:
            trailer_guard.verb_of(words, reading.doubts, [])
        assert reading.doubts == [], (command, reading.doubts)


def test_gh_is_judged_by_its_words() -> None:
    assert_refused(
        "gh pr create", "gh stack push", "gh pr --repo a/b merge 1", "gh -R a/b pr merge"
    )
    assert_refused("gh pr $x merge", "gh co pr merge")
    assert_passes("gh pr view", "gh", "gh pr", "gh pr comment --body 'gh pr merge'", "gh pr -h")


def test_every_command_that_sends_commits_away_is_guarded() -> None:
    assert_refused(
        "gh pr new --fill",
        "gh pr -R a/b new",
        "gh repo create a/b --source . --push",
        "gh repo new --private --source=. --remote up --push=true",
        "gh repo $x a/b --push; gh repo create",
        "gh skill publish --tag v1.0.0",
        "gh skills publish",
        "git http-push https://example.com/r.git main",
        "git cvsexportcommit -c HEAD",
        "git svn commit-diff -r1 HEAD~1 HEAD",
        "bash -c 'gh repo create a/b --push'",
        "bash -c 'gh pr -R a/b new'",
        "bash -c 'gh repo new a/b --push'",
    )
    assert_passes(
        "gh pr new --help",
        "gh repo create a/b --public",
        "gh repo create a/b --source . --push=false",
        "gh repo create --help",
        "gh repo clone a/push new",
        "bash -c 'gh repo create a/b'",
        "bash -c 'gh pr view 1'\necho a new pr of gh",
        "gh release create v1 --notes push",
        "gh repo sync",
        "gh gist create push.txt",
        "git bundle create push.bundle main",
        "git request-pull main origin",
    )


def test_a_long_line_of_common_words_is_read_in_time() -> None:
    line = "echo " + "gh repo new " * 2000
    start = time.monotonic()
    for end, answer in (("", Answer.NO), ("push", Answer.UNSURE)):
        command = f"make; {line}{end}"
        assert trailer_guard.invokes(command, trailer_guard.PUBLISHING)[0] is answer, end
    assert time.monotonic() - start < 5


def test_an_uncertain_reading_has_its_own_message() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_repo(tmp)
        assert run_hook(repo, command="bash -c 'git push'", event="PreToolUse") == (0, "")
        commit(repo, LEAKY)
        code, err = run_hook(repo, command="bash -c 'git push'", event="PreToolUse")
        assert code == 2, err
        assert "could not read one part of it: `bash`.\n" in err, err
        assert "it would publish" not in err, err
        assert "Claude-Session line" in err, err
        code, long = run_hook(repo, command="x" * 5000 + " git push", event="PreToolUse")
        assert code == 2 and len(long) < len(err) + 100, long


def neighbours(tmp: str) -> tuple[str, str]:
    """Two repositories side by side: a clean one and one with a defect."""
    repos: list[str] = []
    for name, message in (("clean", "feat: a\n\n" + SIGNOFF + "\n"), ("leaky", LEAKY)):
        (Path(tmp) / name).mkdir()
        repos.append(make_repo(str(Path(tmp) / name)))
        commit(repos[-1], message)
    return repos[0], repos[1]


# Ways to name the repository `{}` in a command that publishes. Whether the publish
# runs there or in the directory of the session does not matter.
NAMED = (
    "git -C {} push",
    "git --no-pager -C '{}' push",
    "git --git-dir {}/.git push",
    "git --git-dir={}/.git --work-tree=/ push",
    "git --git-dir=/new --work-tree={} push",
    "cd {} && git push",
    "cd -P -- {} && gh pr create --fill",
    'cd "{}"\ngit status\ngit push',
    "pushd {} && git push && popd",
    "(cd {} && git status); git push",
    "echo $(cd {}; pwd) && git push",
    "cd {} && sleep 1 & git push",
    "cd {} | cat; git push",
    "timeout 5 cd {}; git push",
    "! cd {} >new/x && git push",
    "cd new && cd {}; git push",
    "cd {}; cd new; cd - && git push",
    "pushd {}; pushd new; popd; git push",
    "pushd\ncd {}; git push",
    "for i in 1 2; do git push; cd {}; done",
    "while git push; do cd {}; done",
    "test -d x && cd {}; git push",
    "if ls; then cd {}; fi; git push",
    "d={}; cd $d && git push",
    "d='{}' && git -C \"${{d}}\" push",
    'export d={}\ncd "$d"\ngit push',
    "d={}/..; cd $d/repo && git push",
    "d={}; d=/; git -C $d push",
    "git -C\\\n  {} push",
    "cd {} && make && git push",
    "timeout 60 bash -c 'git -C {} push'",
    "sudo git --git-dir={}/.git push",
    "gh repo create a/b --source {} --push",
    "gh repo create a/b --push -s {}",
    "gh repo new a/b --push --source={}",
)


def test_the_session_and_every_named_repository_are_judged() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        clean, leaky = neighbours(tmp)
        for form in NAMED:
            for path in (leaky, "../../leaky/repo"):
                command = form.format(path)
                code, err = run_hook(clean, command=command, event="PreToolUse")
                assert code == 2 and "Claude-Session line" in err, (command, err)
                assert f"In `{os.path.realpath(leaky)}` (run the repair there)" in err, err
            command = form.format(clean)
            code, err = run_hook(leaky, command=command, event="PreToolUse")
            assert code == 2 and "Claude-Session line" in err, (command, err)
            assert "In `" not in err, err
            assert run_hook(clean, command=command, event="PreToolUse") == (0, ""), command


def test_a_repository_is_reported_once() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        clean, leaky = neighbours(tmp)
        command = f"cd {leaky} && ls && git -C {leaky}/.git/.. push"
        for cwd in (clean, leaky):
            _, err = run_hook(cwd, command=command, event="PreToolUse")
            assert err.count("Trailer guard:") == 1, err


def test_a_path_with_a_space_is_found() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        clean, leaky = neighbours(tmp)
        (Path(tmp) / "a b").symlink_to(leaky)
        escaped = f"{tmp}/a\\ b"
        for command in (
            f"cd {escaped} && git push",
            f"cd '{tmp}/a b' && git push",
            f'd="{tmp}/a b"; git -C "$d" push',
        ):
            code, _ = run_hook(clean, command=command, event="PreToolUse")
            assert code == 2, command


def test_the_number_of_named_directories_is_limited() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        places = [str(Path(tmp) / str(number)) for number in range(33)]
        for place in places:
            os.mkdir(place)
        command = "; ".join(f"cd {place}" for place in places)
        assert trailer_guard.named_places(command, tmp) == places[:32]
        values = " ".join(f"d={place}" for place in places)
        assert trailer_guard.named_places(f"{values}; cd $d", tmp) == places[:32]


def test_a_path_that_is_not_written_out_is_not_followed() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        clean, leaky = neighbours(tmp)
        above = os.path.dirname(leaky)
        (Path(above) / "(1)").symlink_to(leaky)
        for command in (
            f"for d in {leaky}; do git -C $d push; done",
            f"d={leaky}/; cd ${{d%/}} && git push",
            f"cd ${{DIR:-{leaky}}} && git push",
            f"cd {above}/{{repo,x}} && git push",
            f"cd {above}/* && git push",
            f"cd $(echo {leaky}) && git push",
            f"cd {above} && cd repo && git push",
            f"bash -c 'cd {above}; git -C repo push'",
            f"GIT_DIR={leaky}/.git git push",
            f"gh skill publish {leaky}",
            'cd "$d" && git push',
            f"d={leaky}; git push",
            f'a={above}; d="$a/repo"; cd "$d" && git push',
            f"cd '{above}/(1)' && git push",
            f'bash -c "cd \\"{leaky}\\" && git push"',
            f"cd $'{leaky}' && git push",
        ):
            assert run_hook(clean, command=command, event="PreToolUse") == (0, ""), command
            code, _ = run_hook(leaky, command=command, event="PreToolUse")
            assert code == 2, command


# Names that no file can have, or that lead to no directory.
IMPOSSIBLE = (
    "\ud83d",
    "a\udc80b",
    "a\0b",
    "x" * 300,
    "x/" * 3000,
    "/dev/null",
    "/dev/null/a",
    "locked",
    "loop",
    "~\ud83d",
    "~nobody-by-that-name",
    "[",
    "\\",
    "",
)
REACHED = (
    "cd '{}' && git push",
    "x=1; cd ./{}/*; git push",
    "pushd {}; popd; git push",
    "cd {}/..; git push",
    "git -C '{}' push",
    'git -C "{}" --git-dir="{}" push',
    "git --git-dir={}/.git push",
    "GIT_DIR='{}' git push",
    "d='{}'; cd $d/* && git push",
    "for d in {} '{}'; do git -C \"$d\" push; done",
    "bash -c 'cd {} && git push'",
    "gh repo create x --push --source '{}'",
)


def test_a_path_that_cannot_exist_is_only_not_known() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        clean, leaky = neighbours(tmp)
        for repo in (clean, leaky):
            (Path(repo) / "locked").mkdir(mode=0)
            (Path(repo) / "loop").symlink_to("loop")
        for form in REACHED:
            for name in IMPOSSIBLE:
                command = form.replace("{}", name)
                answer, _ = trailer_guard.invokes(command, trailer_guard.PUBLISHING)
                assert answer is not Answer.NO, ascii(command)
                for place in trailer_guard.named_places(command, clean):
                    trailer_guard.repo_root(place)
            command = form.replace("{}", "\ud83d")
            assert run_hook(clean, command=command, event="PreToolUse") == (0, ""), ascii(command)
            code, err = run_hook(leaky, command=command, event="PreToolUse")
            assert code == 2 and "trailer-guard blocked this command" in err, ascii((command, err))


def test_a_git_failure_counts_only_in_the_session_repository() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        clean, leaky = neighbours(tmp)
        broken = str(Path(tmp) / "broken")
        git(tmp, "init", "--quiet", broken)
        (Path(broken) / ".git" / "config").write_text("[broken\n")
        command = f"cd {broken} && make; git push"
        assert run_hook(clean, command=command, event="PreToolUse") == (0, "")
        code, err = run_hook(leaky, command=command, event="PreToolUse")
        assert code == 2 and "Claude-Session line" in err, err
        for command in ("git push", f"git -C {clean} push"):
            code, err = run_hook(broken, command=command, event="PreToolUse")
            assert code == 2 and "could not inspect the repository" in err, (command, err)


def test_the_repair_of_an_enclosing_repository_names_it() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        _, leaky = neighbours(tmp)
        inner = str(Path(leaky) / "inner")
        git(leaky, "init", "--quiet", inner)
        code, err = run_hook(inner, command="cd .. && git push", event="PreToolUse")
        assert code == 2 and f"In `{os.path.realpath(leaky)}`" in err, err


def test_a_directory_under_home_is_looked_for() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        clean, leaky = neighbours(tmp)
        for command in ('cd "$HOME/repo" && git push', "git -C ~/repo push"):
            payload = {
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_input": {"command": command},
                "cwd": clean,
            }
            env = {**GIT_ENV, "HOME": str(Path(leaky).parent)}
            code, err = run_raw(json.dumps(payload).encode(), env)
            assert code == 2, (command, err)


def test_a_repository_without_a_work_tree_is_judged() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        clean, leaky = neighbours(tmp)
        bare = str(Path(tmp) / "bare.git")
        git(leaky, "clone", "--quiet", "--bare", leaky, bare)
        git(bare, "update-ref", "refs/remotes/origin/main", "refs/heads/main")
        for command, cwd in ((f"git --git-dir={bare} push", clean), ("git push", bare)):
            code, err = run_hook(cwd, command=command, event="PreToolUse")
            assert code == 2 and "it would publish" in err, (command, err)
            assert "has no work tree" in err and "git worktree add" in err, err
        tree = str(Path(tmp) / "tree")
        git(bare, "worktree", "add", "--quiet", tree, "feature")
        _, err = run_hook(tree, command="git push", event="PreToolUse")
        assert "has no work tree" not in err and "git rebase" in err, err


def test_a_session_directory_that_is_gone_does_not_matter() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        clean, leaky = neighbours(tmp)
        gone = str(Path(tmp) / "gone")
        for form in (
            "cd {} && git push",
            "git -C {} push",
            "cd {} && make && git push",
            "d={}; cd $d && git push",
        ):
            assert run_hook(gone, command=form.format(clean), event="PreToolUse") == (0, ""), form
            code, err = run_hook(gone, command=form.format(leaky), event="PreToolUse")
            assert code == 2 and "Claude-Session line" in err, (form, err)
        # There is nothing left to judge.
        code, err = run_hook(gone, command="git push", event="PreToolUse")
        assert code == 2 and "could not inspect the repository" in err, err
        assert run_hook(gone, command=f"git worktree remove {gone}; git checkout main") == (0, "")


def test_a_report_after_the_command_is_about_the_session_repository() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        clean, leaky = neighbours(tmp)
        assert run_hook(clean, command=f"git -C {leaky} commit") == (0, "")


def test_a_stack_publish_judges_a_layer_already_on_a_remote() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        repo = make_stack(tmp, lower=LEAKY)
        commit(repo, "feat: upper clean\n\n" + SIGNOFF + "\n")
        git(repo, "update-ref", "refs/remotes/origin/part-1", "part-1")
        assert run_hook(repo, command="git push", event="PreToolUse") == (0, "")
        code, err = run_hook(repo, command="gh stack submit", event="PreToolUse")
        assert code == 2, err
        assert "belongs to `part-1`" in err


def run_all(tests: dict[str, Callable[[], None]]) -> int:
    failures = 0
    for name, test in sorted(tests.items()):
        try:
            test()
            print(f"ok   {name}")
        except (Exception, SystemExit) as exc:
            failures += 1
            print(f"FAIL {name}: {type(exc).__name__}: {exc}")
    return 1 if failures else 0


def test_the_runner_reports_any_exception_and_goes_on() -> None:
    def fails() -> None:
        raise AssertionError("no")

    def breaks() -> None:
        raise KeyError("gone")

    def exits() -> None:
        sys.exit(0)

    def passes() -> None:
        pass

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = run_all({"a": fails, "b": breaks, "c": exits, "d": passes})
    assert code == 1
    assert out.getvalue().splitlines() == [
        "FAIL a: AssertionError: no",
        "FAIL b: KeyError: 'gone'",
        "FAIL c: SystemExit: 0",
        "ok   d",
    ]
    with contextlib.redirect_stdout(io.StringIO()):
        assert run_all({"c": passes}) == 0


if __name__ == "__main__":
    sys.exit(run_all({name: fn for name, fn in globals().items() if name.startswith("test_")}))
