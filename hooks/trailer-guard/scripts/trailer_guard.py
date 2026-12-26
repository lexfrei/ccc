#!/usr/bin/env python3
"""Guard for the trailers of this author's commits on the branch.

Two defects, one mechanism. Rewriting a commit message replaces it whole, so
any path that supplies fresh message text (`commit --amend -m`, a rebase
reword driven by GIT_EDITOR, a prepared file copied over $1) drops the
Signed-off-by trailer silently. The same paths are where a harness slips in a
`Claude-Session:` line. Nothing in git objects to any of it and the failure
surfaces in CI or in review hours later.

Two hook events, one script, told apart by `hook_event_name`:

- PostToolUse after a command that writes commits, moves HEAD onto different
  ones, or publishes them: report defects on the branch (exit 2, so the report
  reaches the model) but change nothing. Early warning. A read is not one:
  `git log` cannot change what the guard would say, so firing after it only
  repeats a report the author is already looking at, once per command until
  the commit is repaired.
- PreToolUse before a command that publishes commits (`git push`,
  `git send-email`, `git send-pack`, `git imap-send`, `git subtree push`,
  `git svn dcommit|set-tree`, `git p4 submit`, `gh pr create|ready|merge`,
  `gh stack submit|sync|push|merge|link`): deny it
  while defects remain (exit 2). The repair commands themselves (amend,
  rebase, status, log, `gh stack rebase`) are not blocked over defects,
  otherwise the guard would stand between the author and the fix.

Only commits authored under the identity git would use for a new commit here
(`user.email` as resolved in that repository) are judged, and the repair
recipe rewrites only those: a cherry-pick or a co-author's commit on the same
branch is not this author's message to rewrite, and a plain
`git rebase --signoff` would sign off on their behalf. Without a configured
identity every commit is judged and rewritten.

The judged range is what the command publishes. A branch that sits on another
local branch (a stacked PR, native or hand-chained) is judged from that
branch's tip, so the layer below is never rewritten from here. That layer is
still judged while the command would publish it for the first time; once it is
on a remote it belongs to its own branch's guard. Commands that push a whole
stack judge every layer. Either way a lower layer's defects are attributed to
the branch that owns them instead of getting a recipe that would rewrite that
layer inside this one.

What the guard cannot judge it does not wave through: input it cannot read, or a
git that fails under a command it has to judge, ends in exit 2 as well.

The sign-off check only speaks up in repositories that already sign off (the
upstream base carries trailers). The Claude-Session check applies everywhere:
a session URL is never valid in a commit message.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from typing import Final, NamedTuple

TRAILER: Final[str] = "Signed-off-by"
# Enough history to tell a sign-off repository from a repository that never
# signs off, cheap enough to run after every command that writes history.
BASE_SCAN: Final[int] = 20
# Per-branch override of the base: `git config branch.<name>.trailerGuardBase
# <revision>`. Repo-wide would fit one layer of a stack only, and set to the
# parent it would silence the guard on the parent itself.
OVERRIDE_KEY: Final[str] = "trailerGuardBase"
# The user's settings that change what git prints in the formats used here: one
# puts signature lines between the commits, the other picks the encoding.
FIXED_CONFIG: Final[tuple[str, ...]] = (
    *("-c", "log.showSignature=false"),
    *("-c", "i18n.logOutputEncoding=UTF-8"),
)
DISABLE_COMMAND: Final[str] = "claude plugin disable trailer-guard@claude-code-companions"

SESSION_KEY: Final[str] = "claude-session"
# A trailer is a line that starts with the key and a colon, so prose that names
# one does not count. Not git's own notion of a trailer, which is limited to the
# last paragraph: a session URL one paragraph higher is published all the same.
# A control byte ends a line here just as a line feed does, or it could hide the
# key. The repair recipe has to find the same session lines as SESSION_RE.
LINE_FLAGS: Final[re.RegexFlag] = re.ASCII | re.IGNORECASE | re.MULTILINE
SESSION_RE: Final[re.Pattern[str]] = re.compile(
    rf"(?:^|[\x01-\x08\x0b-\x1f\x7f]){SESSION_KEY}[ \t]*:", LINE_FLAGS
)
SIGNOFF_RE: Final[re.Pattern[str]] = re.compile(rf"^{TRAILER}[ \t]*:.*<[^<>\n]+>", LINE_FLAGS)
# Publishing is decided on what the line runs, not on what it mentions. The
# text zones come out first: a heredoc body, and any quoted argument holding
# more than one word. A quoted single word is an argument, not prose, so it
# stays (`git "push"` is a push).
HEREDOC_RE: Final[re.Pattern[str]] = re.compile(
    r"<<-?\s*(['\"]?)(\w+)\1\n(.*?)(?:\n\s*\2\b|\Z)", re.DOTALL
)
# A heredoc body is pulled out under a placeholder rather than dropped: it
# spans newlines, which the line is cut on, and `bash <<EOF` runs what it
# holds exactly as `bash -c` does.
BODY_MARK: Final[str] = "\x00%d\x00"
BODY_MARK_RE: Final[re.Pattern[str]] = re.compile(r"\x00(\d+)\x00")
SEGMENT_RE: Final[re.Pattern[str]] = re.compile(r"[|;&\n]+")
QUOTE_RE: Final[re.Pattern[str]] = re.compile(r"'([^']*)'|\"([^\"]*)\"")
# A quoted argument is read as a command again only where the line runs one.
SHELL_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:ba|z|da|k|mk|pdk|t?c|a)?sh\b|\bfish\b|\beval\b|\bssh\b"
)
# Command substitution runs whatever holds it, so a double-quoted body that
# contains one is code. Single quotes suppress it, and `'$(git push)'` really
# is a literal.
SUBST_RE: Final[re.Pattern[str]] = re.compile(r"\$\(|`")
# Only git's own global options may sit between `git` and its subcommand, so a
# value handed to an option (`git log --grep push`) is not read as one.
# The long options that take their value as the next argument have to be
# named: without them the value ends the run of options and the verb is no
# longer adjacent to `git`. --exec-path is not one of them, it prints a path
# and exits unless given with =.
GIT_VALUE_OPT: Final[str] = r"--(?:git-dir|work-tree|namespace|attr-source|config-env)"
GIT_GLOBAL: Final[str] = (
    r"(?:\s+(?:-[cC]\s+\S+|" + GIT_VALUE_OPT + r"\s+\S+"
    r"|--[\w-]+(?:=\S*)?|-\w))*"
)
# Right after the verb, a help flag makes the command print its help and nothing
# else. Further along it may be the value of another option, as in
# `git push --push-option --help`, and that one publishes. "Right after" is a
# matter of spaces and tabs in the original line: a line feed starts a new
# command, and CUT stands where text was taken out.
NOT_HELP: Final[str] = r"(?![ \t]+(?:--help|-h)(?:[ \t\n;|&()<>]|$))"
# Blank for every pattern but NOT_HELP.
CUT: Final[str] = "\v"
# Native-stack commands that publish every branch of the stack; sync does so
# with --force-with-lease and is the main push path of a stack, and link pushes
# each branch it is handed before looking up its PR. `gh stack rebase` is local
# and is the stack's repair step.
STACK_PUBLISH_RE: Final[re.Pattern[str]] = re.compile(
    r"\bgh\s+stack\s+(submit|sync|push|merge|link)\b" + NOT_HELP
)
# The ways a commit message leaves this machine: send-pack is the plumbing
# under push, imap-send uploads the mailbox to an IMAP server, subtree push
# splits and pushes the result with the original messages, and the svn and p4
# bridges commit them to the other system. `git format-patch` and `git request-pull`
# are deliberately absent, they write to a file or to stdout and send nothing
# anywhere; `git lfs push` is absent too, it uploads blobs rather than commits,
# so no trailer of yours travels with it.
# STACK_PUBLISH_RE is reused as an alternative here, so both stay in step.
PUBLISH_RE: Final[re.Pattern[str]] = re.compile(
    r"\bgit\b" + GIT_GLOBAL + r"\s+(push|send-email|send-pack|imap-send"
    r"|subtree\s+push|svn\s+(?:dcommit|set-tree)|p4\s+submit)\b" + NOT_HELP + r"|"
    r"\bgh\s+pr\s+(create|ready|merge)\b" + NOT_HELP + r"|" + STACK_PUBLISH_RE.pattern
)

# What the PostToolUse arm fires after: a command that can change the answer.
# These create commits, rewrite them, or move HEAD onto different ones, so the
# report that follows is news. A read (`git log`, `git status`, `git diff`)
# changes nothing, and firing after one repeats a standing report the author
# has already seen, once per command, until the commit is repaired. Publishing
# changes the answer too (a pushed layer stops being this branch's to repair),
# so PUBLISH_RE is reused as an alternative here and the two stay in step;
# `gh stack rebase` is the stack's repair step and its result has to be seen.
# The verb has to sit where a git subcommand sits, as it does for publishing.
LOCAL_RE: Final[re.Pattern[str]] = re.compile(
    r"\bgit\b" + GIT_GLOBAL + r"\s+(commit|merge|rebase|cherry-pick|revert|am"
    r"|reset|checkout|switch|pull|filter-branch)\b" + NOT_HELP + r"|"
    r"\bgh\s+stack\s+rebase\b" + NOT_HELP + r"|" + PUBLISH_RE.pattern
)


class MalformedPayloadError(Exception):
    """The hook input cannot be read as a Bash call."""

    def __init__(self, reason: str, before: bool = True) -> None:
        super().__init__(reason)
        # Input that hides its event counts as a call that has not run yet.
        self.before = before


class GitFailedError(Exception):
    """git gave no answer, as opposed to answering no."""


class Request(NamedTuple):
    """The part of a Bash hook payload the guard reads."""

    command: str
    before: bool
    # None when the payload holds something that cannot be a path. That is an
    # error only for a command the guard has to look into a repository for.
    cwd: str | None


class Tip(NamedTuple):
    sha: str
    branches: list[str]


class Layer(NamedTuple):
    lower: str
    upper: str
    # None for the layer the current branch owns.
    owner: str | None


class Partition(NamedTuple):
    # Nearest first, never empty.
    layers: list[Layer]
    signs_off_base: str


class Commit(NamedTuple):
    header: str
    body: str


class Defects(NamedTuple):
    unsigned: list[str]
    session: list[str]


def strip_text(segment: str) -> tuple[str, list[str]]:
    """The segment without its quoted prose, and that prose separately."""
    texts: list[str] = []

    def quoted(match: re.Match[str]) -> str:
        single = match.group(1) is not None
        body: str = match.group(1) if single else match.group(2)
        if body and not re.search(r"\s", body):
            return body
        if not single and SUBST_RE.search(body):
            # Without its quotes, a flag after leading blanks would pass for one.
            return re.sub(r"^\s", CUT, body)
        texts.append(body)
        return CUT

    return QUOTE_RE.sub(quoted, segment), texts


def invokes(command: str, pattern: re.Pattern[str]) -> bool:
    """Whether the line actually runs a command the pattern describes."""
    bodies: list[str] = []

    def park(match: re.Match[str]) -> str:
        bodies.append(match.group(3))
        return " " + BODY_MARK % (len(bodies) - 1) + " "

    # A shell drops NUL bytes, and one left in would read as a placeholder below.
    command = command.replace("\0", "")
    for segment in SEGMENT_RE.split(HEREDOC_RE.sub(park, command)):
        code, texts = strip_text(segment)
        texts = [BODY_MARK_RE.sub(lambda mark: bodies[int(mark.group(1))], text) for text in texts]
        texts += [bodies[int(index)] for index in BODY_MARK_RE.findall(code)]
        code = BODY_MARK_RE.sub(CUT, code)
        if pattern.search(code):
            return True
        if SHELL_RE.search(code) and any(pattern.search(text) for text in texts):
            return True
    return False


def run_git(args: list[str], cwd: str) -> subprocess.CompletedProcess[str]:
    # Paths, names and messages are UTF-8 whatever the locale says, and bytes that
    # are not survive the way out of git and back in.
    argv = [
        arg.encode("utf-8", "surrogateescape") for arg in ("git", *FIXED_CONFIG, "-C", cwd, *args)
    ]
    try:
        done = subprocess.run(
            argv,
            capture_output=True,
            timeout=10,
            # repo_root() tells answers apart by their English wording.
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise GitFailedError(f"`git {args[0]}` did not run: {error}") from error
    # Not text mode, which would turn a CR inside a message into a line break.
    out, err = (raw.decode("utf-8", "surrogateescape") for raw in (done.stdout, done.stderr))
    return subprocess.CompletedProcess(args, done.returncode, out, err)


def failure(args: list[str], done: subprocess.CompletedProcess[str]) -> GitFailedError:
    reason = done.stderr.strip() or f"exit code {done.returncode}"
    return GitFailedError(f"`git {args[0]}` failed: {reason}")


def git(args: list[str], cwd: str) -> str:
    done = run_git(args, cwd)
    if done.returncode != 0:
        raise failure(args, done)
    return done.stdout.strip()


def ask_git(args: list[str], cwd: str) -> str | None:
    """For the queries whose exit code 1 means there is no such thing."""
    done = run_git(args, cwd)
    if done.returncode == 1:
        return None
    if done.returncode != 0:
        raise failure(args, done)
    return done.stdout.strip()


def resolve(revision: str, cwd: str) -> str | None:
    return ask_git(["rev-parse", "--verify", "--quiet", f"{revision}^{{commit}}"], cwd)


def repo_root(cwd: str) -> str | None:
    """The work tree to judge, or None where there is none."""
    args = ["rev-parse", "--show-toplevel"]
    done = run_git(args, cwd)
    if done.returncode == 0:
        return done.stdout.strip()
    if "not a git repository" in done.stderr or "must be run in a work tree" in done.stderr:
        return None
    raise failure(args, done)


def integration_fork(cwd: str, head: str) -> str | None:
    """Where this branch left the integration branch, or None.

    Deliberately NOT `@{upstream}`: a branch tracks itself on the remote, so a
    defective commit that has already been pushed lands inside the base and the
    guard reports clean on the very branch that is red in CI.

    Resolved once, never by trying candidates until one yields commits: a
    search that stops at the first ref producing a non-empty answer is a search
    for a reason to fire, and a stale local `main` supplies one every time.
    """
    integration = ask_git(["symbolic-ref", "--short", "--quiet", "refs/remotes/origin/HEAD"], cwd)
    if not integration:
        for candidate in ("origin/main", "origin/master"):
            if resolve(candidate, cwd):
                integration = candidate
                break
    if not integration or not resolve(integration, cwd):
        return None

    merge_base = ask_git(["merge-base", "HEAD", integration], cwd)
    # merge_base == HEAD means HEAD is an ancestor of the integration branch:
    # nothing of this branch's own to judge.
    if not merge_base or merge_base == head:
        return None
    return merge_base


def override(cwd: str) -> tuple[str, str] | None:
    """(merge-base with the configured revision, its name), or None.

    A value that does not resolve, or shares no history with HEAD, is ignored
    rather than trusted: a typo must not switch the guard off.
    """
    branch = ask_git(["symbolic-ref", "--short", "--quiet", "HEAD"], cwd)
    if not branch:
        return None
    value = ask_git(["config", "--get", f"branch.{branch}.{OVERRIDE_KEY}"], cwd)
    if not value:
        return None
    # A revision that cannot exist, such as a reflog entry past the end, exits 128.
    known = run_git(["rev-parse", "--verify", "--quiet", f"{value}^{{commit}}"], cwd)
    if known.returncode in (1, 128):
        return None
    merge_base = ask_git(["merge-base", "HEAD", value], cwd)
    return (merge_base, value) if merge_base else None


def local_tips(cwd: str) -> dict[str, list[str]]:
    """{commit: [local branch names]} for every local branch tip.

    Read from the ref store, not from `%D`: `--decorate-refs` does not reach
    `%D` before git 2.35, and there only when stdout is a terminal, so a piped
    call gets remote-tracking refs anyway. This branch's own pushed copy would
    then close the layer and the commits it already published would drop out of
    the judged range, which is the `@{upstream}` hazard. A ref name cannot hold
    a space, so one separates the two fields; it can hold a comma, which is why
    a decoration list cannot be split on one.
    """
    raw = git(["for-each-ref", "--format=%(objectname) %(refname:short)", "refs/heads/"], cwd)
    tips: dict[str, list[str]] = {}
    for record in raw.splitlines():
        sha, _, name = record.partition(" ")
        if sha and name:
            tips.setdefault(sha, []).append(name)
    return tips


def published(cwd: str, sha: str) -> bool:
    """Whether some remote-tracking ref already contains this commit."""
    return bool(git(["for-each-ref", "--count=1", "--contains", sha, "refs/remotes/"], cwd))


def first_parent_line(cwd: str, fork: str) -> list[Tip]:
    """The commits from HEAD down to (excluding) the fork, with the local branches at each.

    Only local branches carry ownership: a tag says nothing about it, and a
    remote-tracking ref is the `@{upstream}` hazard again. Branches above HEAD
    are not ancestors of HEAD and never appear.
    """
    raw = git(["log", "--first-parent", "--format=%H", f"{fork}..HEAD"], cwd)
    tips = local_tips(cwd)
    return [Tip(sha, tips.get(sha, [])) for sha in raw.splitlines()]


def partition_history(cwd: str) -> Partition | None:
    """This branch's history cut into layers, or None when there is nothing to judge.

    The first entry is this branch's own layer: from the nearest local branch
    tip on the first-parent line (or the configured override) up to HEAD. Each
    further entry is a layer beneath it, named after the branch whose tip
    closes it. With nothing beneath, the single layer runs from the
    integration fork, which is the non-stacked case and today's behavior.

    A branch whose tip is HEAD is not a parent: a parent lies strictly below.
    Otherwise a fresh layer and a backup branch at HEAD would each treat the
    other as the base and both would go quiet.
    """
    head = resolve("HEAD", cwd)
    if not head:
        return None
    fork = integration_fork(cwd, head)
    forced = override(cwd)

    if forced:
        base, name = forced
        if base == head:
            return None
        if not fork:
            return Partition([Layer(base, "HEAD", None)], base)
    elif not fork:
        return None

    line = first_parent_line(cwd, fork)
    boundaries = [tip for tip in line[1:] if tip.branches]
    if forced:
        # The override is this layer's base whatever the line says; branches
        # beneath it keep their attribution, anything else is dropped.
        base, name = forced
        position = {tip.sha: index for index, tip in enumerate(line)}
        at = position.get(base)
        beneath = [tip for tip in boundaries if at is not None and position[tip.sha] > at]
        boundaries = [] if base == fork else [Tip(base, [name]), *beneath]

    out: list[Layer] = []
    upper = "HEAD"
    owner: str | None = None
    for sha, names in boundaries:
        out.append(Layer(sha, upper, owner))
        upper, owner = sha, ", ".join(names)
    out.append(Layer(fork, upper, owner))
    return Partition(out, fork)


def signs_off(root: str, base: str) -> bool:
    """Whether the integration history carries sign-offs at all.

    Plain -N bounds the traversal itself; -N with --grep bounds only the
    matches printed and walks all reachable history when nothing matches, so
    the trailer check happens here instead.
    """
    recent = git(["log", "--no-merges", f"-{BASE_SCAN}", "--format=%B", base], root)
    return SIGNOFF_RE.search(recent) is not None


def own_commits(root: str, layer: Layer, me: str) -> list[Commit]:
    """This author's commits in the layer; a header is the short sha and the subject."""
    # A commit message can hold any byte but NUL.
    log = ["log", "-z", "--no-merges", "--format=%h %s%x00%ae%x00%B"]
    fields = git([*log, f"{layer.lower}..{layer.upper}"], root).split("\0")
    out: list[Commit] = []
    for at in range(0, len(fields) - 2, 3):
        header, email, body = fields[at : at + 3]
        if me and email.strip().lower() != me.lower():
            continue
        out.append(Commit(header.strip(), body))
    return out


def repair_recipe(base: str, me: str) -> str:
    # The author's sign-off is dropped first, because `commit --signoff` adds a
    # second one when another trailer follows it. It is recognized by the address,
    # since spacing and the name may differ. A dropped session line takes its
    # folded continuation lines along.
    fix = (
        "git log -1 --no-show-signature --encoding=UTF-8 --format=%B | LC_ALL=C awk "
        '"{sub(/\\r\\$/, \\"\\"); gsub(/[\\001-\\010\\013-\\037\\177]/, \\"\\n\\"); print}" | '
        'WHO="$(git var GIT_COMMITTER_IDENT)" LC_ALL=C awk "'
        'BEGIN {mail = tolower(ENVIRON[\\"WHO\\"]); sub(/^[^<]*/, \\"\\", mail); '
        'sub(/>.*/, \\">\\", mail)} '
        "{line = tolower(\\$0)} "
        f"line ~ /^{SESSION_KEY}[ \\t]*:/ {{drop = 1; next}} "
        "drop && /^[ \\t]/ {next} {drop = 0} "
        'line ~ /^signed-off-by[ \\t]*:/ && index(line, mail) {next} {print}" | '
        "git -c i18n.commitEncoding=UTF-8 -c trailer.separators=: "
        "commit --amend --allow-empty --cleanup=whitespace --signoff -F -"
    )
    if me:
        author = 'git log -1 --no-show-signature --format=%ae | tr "[:upper:]" "[:lower:]"'
        fix = f'if [ "$({author})" = {shlex.quote(me.lower())} ]; then {fix}; fi'
    return f"git rebase {base} --exec {shlex.quote(fix)}"


def plural(count: int, singular: str, plural_form: str) -> str:
    return singular if count == 1 else plural_form


def defects(root: str, layer: Layer, me: str, dco: bool) -> Defects:
    """Headers of the defective ones among this author's commits in the layer."""
    mine = own_commits(root, layer, me)
    unsigned = [header for header, body in mine if not SIGNOFF_RE.search(body)] if dco else []
    session = [header for header, body in mine if SESSION_RE.search(body)]
    return Defects(unsigned, session)


def own_layer_reports(root: str, layer: Layer, me: str, dco: bool, hint: str) -> list[str]:
    unsigned, session = defects(root, layer, me, dco)
    reports: list[str] = []
    if unsigned:
        count = len(unsigned)
        reports.append(
            f"DCO guard: {count} {plural(count, 'commit carries', 'commits carry')} "
            f"no {TRAILER} trailer on this branch.\n" + "\n".join(unsigned) + "\n"
            "If you rewrite a commit message by any means, the replacement text must "
            "carry the trailer itself."
        )
    if session:
        count = len(session)
        reports.append(
            f"Trailer guard: {count} {plural(count, 'commit carries', 'commits carry')} "
            "a Claude-Session line on this branch.\n" + "\n".join(session) + "\n"
            "A session URL never belongs in a commit message, whatever asked for it."
        )
    if reports:
        scope = (
            f"only commits authored as {me}; other authors' commits pass through untouched"
            if me
            else "every commit in the range, since no user.email is configured here"
        )
        reports.append(
            f"Repair recipe, rewriting {scope}:\n{repair_recipe(layer.lower, me)}\n"
            "Rewritten commits are re-signed only when `commit.gpgsign` is set or "
            "`--gpg-sign` is passed." + hint
        )
    return reports


def lower_layer_report(root: str, layer: Layer, me: str, dco: bool) -> str | None:
    """Defects beneath this branch, attributed to the branch that owns them.

    No recipe: a rebase from here would rewrite that branch's commits inside
    this one and the two would diverge. The guard on that branch prints the
    recipe for exactly these commits.
    """
    unsigned, session = defects(root, layer, me, dco)
    tagged: dict[str, list[str]] = {}
    for header in unsigned:
        tagged.setdefault(header, []).append(f"no {TRAILER}")
    for header in session:
        tagged.setdefault(header, []).append("Claude-Session line")
    if not tagged:
        return None
    count = len(tagged)
    lines = [f"{header} ({'; '.join(why)})" for header, why in tagged.items()]
    return (
        f"Trailer guard: {count} defective {plural(count, 'commit', 'commits')} "
        f"below this branch {plural(count, 'belongs', 'belong')} to `{layer.owner}`.\n"
        + "\n".join(lines)
        + "\n"
        f"Switch to `{layer.owner}` and repair there (the guard prints the recipe), then rebase "
        "the branches above it (`gh stack rebase`, or `git rebase --onto`)."
    )


def reports_for(root: str, whole_stack: bool, publishing: bool) -> list[str]:
    me = ask_git(["config", "user.email"], root) or ""
    partition = partition_history(root)
    if partition is None:
        return []
    dco = signs_off(root, partition.signs_off_base)

    hint = ""
    if whole_stack and len(partition.layers) == 1:
        branch = ask_git(["symbolic-ref", "--short", "--quiet", "HEAD"], root) or "<branch>"
        hint = (
            "\nNo local branch lies beneath this one, so the whole range counts as this branch. "
            "If it sits on another branch, rebase onto that branch first (`gh stack rebase` or "
            "`git rebase <parent>`), or record it: "
            f"`git config branch.{branch}.{OVERRIDE_KEY} <parent>`."
        )
    reports = own_layer_reports(root, partition.layers[0], me, dco, hint)
    if not publishing:
        # Nothing leaves the machine, so a layer this branch does not own is not
        # this command's business; the guard on that branch reports it.
        return reports
    for layer in partition.layers[1:]:
        # A push carries the whole ancestry, so a layer that is on no remote yet
        # is published by it and has to be judged here. One that is already
        # there gains nothing from this push, and holding the branch for a
        # defect it does not own is what judging from the integration branch
        # used to do. Layers run nearest first along the first-parent line, so
        # every layer below a published one is an ancestor of it and published
        # too: stop rather than ask again. A stack-wide command re-pushes every
        # layer and skips none.
        if not whole_stack and published(root, layer.upper):
            break
        report = lower_layer_report(root, layer, me, dco)
        if report:
            reports.append(report)
    return reports


def usable_path(value: object) -> str | None:
    if value is None or value == "":
        return "."
    if not isinstance(value, str) or "\0" in value:
        return None
    try:
        value.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        return None
    return value


def read_request() -> Request | None:
    """The request on stdin, or None when it is not about a Bash command."""
    try:
        payload: object = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    except (ValueError, RecursionError) as error:
        raise MalformedPayloadError("it is not valid JSON") from error
    if not isinstance(payload, dict):
        raise MalformedPayloadError("it is not a JSON object")
    tool_name: object = payload.get("tool_name")
    event: object = payload.get("hook_event_name")
    before = event != "PostToolUse"
    if not isinstance(tool_name, str):
        raise MalformedPayloadError("tool_name is missing or not a string", before)
    if tool_name != "Bash":
        return None
    if event not in ("PreToolUse", "PostToolUse"):
        raise MalformedPayloadError("hook_event_name is missing or unknown")
    tool_input: object = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        raise MalformedPayloadError("tool_input is missing or not a JSON object", before)
    command: object = tool_input.get("command")
    if not isinstance(command, str):
        raise MalformedPayloadError("tool_input.command is missing or not a string", before)
    return Request(
        command=command,
        before=before,
        cwd=usable_path(payload.get("cwd")),
    )


def not_judged(problem: str, before: bool) -> int:
    outcome = (
        "The command is refused, because the guard does not guess whether it is safe to run."
        if before
        else "The commit trailers on this branch were not checked."
    )
    print(
        f"trailer-guard {problem}.\n{outcome}\n"
        f"If the guard itself is at fault, turn it off: run `{DISABLE_COMMAND}` in a terminal "
        "outside this session, then restart the session.",
        file=sys.stderr,
    )
    return 2


def main() -> int:
    try:
        request = read_request()
    except MalformedPayloadError as error:
        return not_judged(f"could not read the hook input: {error}", error.before)
    if request is None:
        return 0
    if not invokes(request.command, PUBLISH_RE if request.before else LOCAL_RE):
        return 0
    if request.cwd is None:
        return not_judged("could not read the hook input: cwd is not a path", request.before)

    whole_stack = request.before and invokes(request.command, STACK_PUBLISH_RE)
    try:
        root = repo_root(request.cwd)
        reports = reports_for(root, whole_stack, request.before) if root else []
    except GitFailedError as error:
        return not_judged(f"could not inspect the repository: {error}", request.before)
    if not reports:
        return 0

    if request.before:
        what = "the stack" if whole_stack else "the branch"
        reports.insert(
            0,
            f"trailer-guard blocked this command: it would publish {what} with the "
            "defects below. Repair first, then run it again.",
        )
    print("\n\n".join(reports), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
