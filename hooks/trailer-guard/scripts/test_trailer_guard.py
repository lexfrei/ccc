#!/usr/bin/env python3
"""Runnable check for trailer_guard.py. Run: python3 test_trailer_guard.py"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Final
from unittest import mock

import trailer_guard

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
    push, runs = trailer_guard.PUBLISH_RE, trailer_guard.invokes
    for cmd in (
        "echo '' git push",
        'echo "`git push origin x`"',
        "bash <<EOF\ngit push",
        'bash -c "cat <<EOF\ngit push\nEOF\n"',
    ):
        assert runs(cmd, push), cmd
    for cmd in (
        "",
        "echo '$(git push origin x)'",
        "cat <<EOF\ngit push\nEOF",
        "bash -c 'ls -la'",
    ):
        assert not runs(cmd, push), cmd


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


def test_known_limits_stay_where_they_are() -> None:
    """Not the wanted answers: a change in any of them has to be a decision."""
    push, runs = trailer_guard.PUBLISH_RE, trailer_guard.invokes
    assert not runs("git help push", push)
    assert not runs("g=git; $g push", push)
    assert not runs("$(command -v git) push", push)
    assert runs("git commit -m 'a; git push'", push)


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
