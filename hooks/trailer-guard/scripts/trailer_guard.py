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
  `gh pr create`, `gh stack submit` and the like, all in PUBLISHING): deny it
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
git that fails under a command it has to judge, ends in exit 2 as well. A command
whose text it cannot read for certain counts as publishing if it mentions that.

The sign-off check only speaks up in repositories that already sign off (the
upstream base carries trailers). The Claude-Session check applies everywhere:
a session URL is never valid in a commit message.
"""

from __future__ import annotations

import enum
import itertools
import json
import os
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass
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
# The commands that send commit messages away: send-pack is the plumbing under
# push, imap-send uploads the mailbox to an IMAP server, subtree push splits and
# pushes the result with the original messages, and the svn and p4 bridges commit
# them to the other system. `git format-patch` and `git request-pull` are
# deliberately absent, they write to a file or to stdout and send nothing
# anywhere; `git lfs push` is absent too, it uploads blobs rather than commits, so
# no trailer of yours travels with it.
#
# The stack commands publish every branch of the stack; sync does so with
# --force-with-lease and is the main push path of a stack, and link pushes each
# branch it is handed before looking up its PR. `gh stack rebase` is local and is
# the stack's repair step.
Verbs = frozenset[tuple[str, ...]]
STACK_PUBLISHING: Final[Verbs] = frozenset(
    ("gh", "stack", verb) for verb in ("submit", "sync", "push", "merge", "link")
)
PUBLISHING: Final[Verbs] = STACK_PUBLISHING | {
    *(("git", verb) for verb in ("push", "send-email", "send-pack", "imap-send", "http-push")),
    ("git", "cvsexportcommit"),
    ("git", "subtree", "push"),
    ("git", "svn", "dcommit"),
    ("git", "svn", "set-tree"),
    ("git", "svn", "commit-diff"),
    ("git", "p4", "submit"),
    *(("gh", "pr", verb) for verb in ("create", "new", "ready", "merge")),
    # The last word stands for the option.
    ("gh", "repo", "create", "push"),
    ("gh", "repo", "new", "push"),
    # It pushes the commits the remote lacks before it makes a release.
    ("gh", "skill", "publish"),
    ("gh", "skills", "publish"),
}
# What the PostToolUse arm fires after: a command that can change the answer.
# These create commits, rewrite them, or move HEAD onto different ones, so the
# report that follows is news. A read (`git log`, `git status`, `git diff`)
# changes nothing, and firing after one repeats a standing report the author
# has already seen, once per command, until the commit is repaired. Publishing
# changes the answer too (a pushed layer stops being this branch's to repair).
CHANGING: Final[Verbs] = PUBLISHING | {
    *(("git", verb) for verb in ("commit", "merge", "rebase", "cherry-pick", "revert", "am")),
    *(("git", verb) for verb in ("reset", "checkout", "switch", "pull", "filter-branch")),
    ("gh", "stack", "rebase"),
}


class Modelled(NamedTuple):
    """Everything `read_command` claims to understand."""

    # Words that stand before a command and change nothing in it.
    keywords: frozenset[str]
    # Programs that run the command after them, and the arguments they take first.
    wrappers: dict[str, re.Pattern[str]]
    # Programs that never run the text they are given.
    programs: frozenset[str]
    # The same for the commands of git and gh.
    git: frozenset[str]
    gh: frozenset[str]
    # Those of the above that do run or evaluate text in some arguments, and what
    # each argument has to look like for that not to happen.
    arguments: dict[str, re.Pattern[str]]
    # Settings that git never runs, by their key.
    settings: re.Pattern[str]
    # Expansions with nothing inside that the shell would run.
    expansion: re.Pattern[str]
    redirection: re.Pattern[str]
    separator: re.Pattern[str]


def names(text: str) -> frozenset[str]:
    return frozenset(text.split())


# `-v` evaluates an index in the name after it.
TEST_WORD_RE: Final[re.Pattern[str]] = re.compile(r"-(?:[a-uw-z]|[a-z]{2})|[^-\0].*|", re.DOTALL)
FETCH_WORD_RE: Final[re.Pattern[str]] = re.compile(
    r"--(?:all|append|atomic|depth(?:=\d+)?|dry-run|ff|ff-only|force|no-ff|no-rebase|no-tags|prune"
    r"|prune-tags|quiet|rebase|tags|unshallow|verbose)|-[A-Za-z]+|[^-\0].*"
)
# After a bare `--` come options of `git clone`.
GH_CLONE_WORD_RE: Final[re.Pattern[str]] = re.compile(r"-{0,2}[^-\0].*", re.DOTALL)
ASSIGNMENT_RE: Final[re.Pattern[str]] = re.compile(r"([A-Za-z_]\w*)\+?=", re.ASCII)
NOTHING_RE: Final[re.Pattern[str]] = re.compile(r"(?!)")


# A command made only of these is read for certain. Anything else is a doubt, and
# in doubt a command that mentions a guarded one counts as running it. So a
# program belongs here only if no argument, input or variable makes it run text,
# `arguments` aside. Leaving one out costs a refusal, adding a wrong one lets a
# publish through.
MODELLED: Final = Modelled(
    keywords=names("if then elif else while until do done fi { } !"),
    wrappers={
        "command": NOTHING_RE,
        "env": ASSIGNMENT_RE,
        "exec": NOTHING_RE,
        "nohup": NOTHING_RE,
        "time": re.compile(r"-p\Z"),
        "timeout": re.compile(r"(?:\d+(?:\.\d+)?[smhd]?|--foreground|--preserve-status)\Z"),
    },
    programs=names(
        ": [ awk basename break cat cd cmp col column comm continue cp cut date diff dirname du "
        "echo egrep exit export false fgrep file fold grep head jobs jq kill ln ls md5 mkdir "
        "mktemp mv nl paste pgrep popd printf ps pushd pwd read readlink realpath return rm rmdir "
        "seq set shasum shift sleep sort stat tac tail tee test touch tr true type uname uniq "
        "unset uptime wait wc which whoami"
    ),
    git=names(
        "add am apply blame branch bundle cat-file check-ignore checkout cherry cherry-pick clean "
        "commit commit-tree config describe diff diff-tree fetch for-each-ref format-patch grep "
        "hash-object help init lfs log ls-files ls-remote ls-tree merge merge-base mv name-rev "
        "notes pull range-diff rebase reflog remote request-pull reset restore rev-list rev-parse "
        "revert rm shortlog show show-ref stash status switch symbolic-ref tag update-index "
        "update-ref var version worktree write-tree"
    ),
    gh=names(
        "api auth browse cache gist issue label pr project release repo ruleset run search stack "
        "status variable workflow"
    ),
    arguments={
        "[": TEST_WORD_RE,
        "awk": re.compile(r"-[vF].*|\||(?!-)(?:(?!system|getline|[|@\0]).)*", re.DOTALL),
        "export": re.compile(r"-[np]+|[A-Za-z_]\w*(?:=.*)?", re.DOTALL),
        "gh gist": GH_CLONE_WORD_RE,
        "gh repo": GH_CLONE_WORD_RE,
        "git config": re.compile(
            r"--(?:global|local|system|worktree|get|get-all|get-regexp|list|add|unset|unset-all"
            r"|replace-all|show-origin|show-scope|name-only|null|bool|int|path|type=\w+)"
            r"|-[lz]+|[^-].*|",
            re.DOTALL,
        ),
        "git fetch": FETCH_WORD_RE,
        "git grep": re.compile(
            r"--(?:|and|or|not|all-match|cached|untracked|no-index|line-number|ignore-case|count"
            r"|name-only|files-with-matches|files-without-match|fixed-strings|extended-regexp"
            r"|perl-regexp|word-regexp|heading|break|quiet|text|recursive)"
            r"|-[A-NP-Za-z0-9]+|[^-\0].*",
            re.DOTALL,
        ),
        "git lfs": re.compile(
            r"checkout|env|fetch|fsck|install|lock|locks|ls-files|prune|pull|push|status|track"
            r"|uninstall|unlock|untrack|update|version"
        ),
        "git ls-remote": re.compile(
            r"--(?:heads|branches|tags|refs|quiet|exit-code|get-url|symref|sort=[\w:-]+)"
            r"|-[bhqt]+|[^-\0].*"
        ),
        "git pull": FETCH_WORD_RE,
        "git rebase": re.compile(
            r"--(?:onto|continue|abort|skip|quit|root|signoff|interactive|autosquash|autostash"
            r"|no-autosquash|no-autostash|update-refs|no-update-refs|rebase-merges|keep-base"
            r"|force-rebase|no-ff|no-verify|gpg-sign|no-gpg-sign|quiet|verbose|show-current-patch)"
            r"|-[fiknpqrvS]+|[^-\0].*"
        ),
        "jobs": re.compile(r"-[lnprs]+"),
        "printf": re.compile(r"--|[^-\0].*", re.DOTALL),
        "read": re.compile(r"-?\w+"),
        "set": re.compile(
            r"[-+][a-jl-zA-GI-Z]+"
            r"|allexport|errexit|errtrace|noclobber|noglob|nounset|pipefail|verbose|xtrace"
        ),
        "sort": re.compile(
            r"-(?:[A-Za-z].*)?|[^-\0].*"
            r"|--(?:unique|reverse|numeric-sort|general-numeric-sort|version-sort|zero-terminated)"
        ),
        "test": TEST_WORD_RE,
        "unset": re.compile(r"-?\w+"),
        "wait": re.compile(r"-[fn]+|\d+"),
    },
    settings=re.compile(
        r"(?:user|color|i18n|push|init)\.\w+|(?:commit|tag)\.gpgsign|pull\.rebase"
        r"|branch\..+\.(?:remote|merge|rebase|trailerguardbase)|trailer\.separators|log\.\w+",
        re.IGNORECASE,
    ),
    # No names in arithmetic: the shell evaluates what they hold, and that can run a
    # command. Nor `${name@P}` and `${!name}`, which do the same.
    expansion=re.compile(
        r"\$(?:[A-Za-z_]\w*|[0-9@*#?$!-])"
        r"|\$\{#?(?:\w+|[@*#?])(?:\[(?:\d+|[@*])\])?"
        r"(?:(?::?[-+=?]|[#%/^,])[\w\s./:;,@%+=#*?^~!|&\[\]-]*|:[\d: -]+)?\}"
        r"|\$\(\([\d\s+*/%<>=!&|^~?:,-]*\)\)",
        re.ASCII,
    ),
    redirection=re.compile(r"&>>?|<<<|<<-?|<>|<&|>>|>&|>\||<|>"),
    separator=re.compile(r"&&|\|\||\|&|[;|&]"),
)
SYSTEM_DIRECTORY_RE: Final[re.Pattern[str]] = re.compile(r"(?:/usr|/usr/local|/opt/homebrew)?/bin/")
# git's global options that take their value as the next argument have to be named,
# or the value would be read as the subcommand. --exec-path is not one of them, it
# prints a path and exits unless given with =.
GIT_VALUE_OPTIONS: Final[frozenset[str]] = frozenset(
    ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--attr-source", "--config-env")
)
GIT_FLAG_RE: Final[re.Pattern[str]] = re.compile(
    r"-[hpPv]|--(?:help|version|paginate|no-pager|bare|no-replace-objects|no-optional-locks"
    r"|no-lazy-fetch|no-advice|(?:literal|glob|noglob|icase)-pathspecs|exec-path"
    r"|(?:exec-path|git-dir|work-tree|namespace|attr-source)=.*)",
    re.DOTALL,
)
GH_VALUE_OPTIONS: Final[frozenset[str]] = frozenset(("-R", "--repo"))
GH_FLAG_RE: Final[re.Pattern[str]] = re.compile(r"--repo=.*")
PUSH_OPTION_RE: Final[re.Pattern[str]] = re.compile(r"--push(?:=(?![fF0]).*)?")
# Right after the verb, a help flag makes the command print its help and nothing
# else. Further along it may be the value of another option, as in
# `git push --push-option --help`, and that one publishes.
HELP_FLAGS: Final[tuple[str, ...]] = ("--help", "-h")
# Variables whose value a program or the shell itself may run, evaluate as
# arithmetic, or that decide how the shell reads what follows.
LIVE_VARIABLE_RE: Final[re.Pattern[str]] = re.compile(
    r"GIT_(?!(?:AUTHOR|COMMITTER)_|(?:TERMINAL_PROMPT|OPTIONAL_LOCKS|DIR)\Z)\w+"
    r"|\w*(?:EDITOR|PAGER|BROWSER)|VISUAL|PATH|IFS|ENV|BASH\w*|SHELLOPTS|PS4|PROMPT_COMMAND"
    r"|LESS(?:OPEN|CLOSE)|SECONDS|S?RANDOM|HISTCMD|OPTIND"
)
# Values that make even such a variable harmless.
IDLE_VALUES: Final[tuple[str, ...]] = ("", ":", "true", "cat", "/dev/null")
# No operators inside quotes, for what looks like a quoted path there may be what is
# between two of them.
WRITTEN: Final[str] = r"""((?:"[^"\n;&|()<>]*"|'[^'\n;&|()<>]*'|\\.|[^\s\\"'`;&|()<>])+)"""
PLACE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:\b(?:cd|pushd)(?:[ \t]+-[-\w]+)*[ \t]+|-C[ \t]*|--(?:git-dir|work-tree)[= \t][ \t]*"
    r"|\bgh[ \t]+repo[ \t]+(?:create|new)\b[^\n;&|]*?[ \t](?:--source[= \t]|-s)[ \t]*)" + WRITTEN
)
SETTING_RE: Final[re.Pattern[str]] = re.compile(rf"\b(\w+)={WRITTEN}")
VARIABLE_RE: Final[re.Pattern[str]] = re.compile(r"\$\{?(\w+)\}?")
PLACES_LIMIT: Final[int] = 32
# Stands in a word for what only a running shell knows. A shell drops NUL bytes,
# so none is left in the command itself.
UNKNOWN: Final[str] = "\0"
BACKTICKS_RE: Final[re.Pattern[str]] = re.compile(r"`((?:[^`\\]|\\.)*)`", re.DOTALL)
STRING_RE: Final[re.Pattern[str]] = re.compile(r"[^\\$`\"]+|.", re.DOTALL)
WORD_RE: Final[re.Pattern[str]] = re.compile(r"[^\\'\"$`;&|()<>\s#]+|.", re.DOTALL)
# Expansions that give a number, and those that give several words even in quotes.
NUMBER_RE: Final[re.Pattern[str]] = re.compile(r"\$(?:[?#$]|\{#\w+\})", re.ASCII)
ASSIGNING_RE: Final[re.Pattern[str]] = re.compile(r"\$\{(\w+)(?:\[[^]]*\])?:?=")
LIST_RE: Final[re.Pattern[str]] = re.compile(r"\$(?:@|\{@|\{\w+\[@)")
# What a pattern or a brace expansion makes of a word is not known either.
PATTERN_RE: Final[re.Pattern[str]] = re.compile(r"[*?\[{]")
COMPARISON_RE: Final[re.Pattern[str]] = re.compile(r"[=!]?=|[<>]|-(?:eq|ne|l[te]|g[te]|[no]t|ef)")
DESCRIPTOR_RE: Final[re.Pattern[str]] = re.compile(r"\d+|\{\w+\}")
# The shell joins lines before it looks for operators, the reader does so between
# words and inside plain ones.
SAFE_JOIN_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:\s?|\S(?=\\\n(?:\s|\Z))|[\w./=:,@%+'\"-](?=\\\n[\w./=:,@%+'\"-]))\\\n(?s:.?)"
)
# A backslash that joins two lines, in a heredoc body.
JOINED_RE: Final[re.Pattern[str]] = re.compile(r"(?<!\\)(?:\\\\)*\\$", re.MULTILINE)
QUOTING_RE: Final[re.Pattern[str]] = re.compile(r"\\\n|\$(?=['\"])|[\\'\"]")
ESCAPE_RE: Final[re.Pattern[str]] = re.compile(
    r"\\(?:x([0-9a-fA-F]{1,2})|u([0-9a-fA-F]{1,4})|U([0-9a-fA-F]{1,8})|([0-7]{1,3})|[abefnrtv])"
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


class Answer(enum.Enum):
    """Whether a command runs one of the given commands."""

    NO = "no"
    YES = "yes"
    # It mentions one, and there is no telling what it runs.
    UNSURE = "unsure"


@dataclass
class Word:
    text: str = ""
    quoted: bool = False
    # Outside quotes the shell may turn it into no word, or into several.
    open: bool = False


class Heredoc(NamedTuple):
    delimiter: str
    strips_tabs: bool
    literal: bool


class Reading(NamedTuple):
    commands: list[list[Word]]
    doubts: list[str]


class ShellReader:
    """One pass over the source that collects simple commands and doubts."""

    def __init__(self, source: str) -> None:
        self.source = source
        self.at = 0
        self.commands: list[list[Word]] = []
        self.doubts: list[str] = []

    def starts(self, *prefixes: str) -> bool:
        return self.source.startswith(prefixes, self.at)

    def take(self, pattern: re.Pattern[str]) -> str:
        found = pattern.match(self.source, self.at)
        if not found:
            return ""
        self.at = found.end()
        return found.group()

    def unclosed(self, what: str) -> None:
        self.doubts.append(what)
        self.at = len(self.source)

    def script(self, closer: str = "", pending: list[Heredoc] | None = None) -> None:
        """Commands up to the closer or to the end."""
        words: list[Word] = []
        # A subshell reads the bodies that the line around it still waits for.
        heredocs: list[Heredoc] = [] if pending is None else pending
        operator = ""
        grouped = False
        while True:
            start = self.at
            word = self.word()
            if heredocs and re.search(r"[(`](?s:.*)\n", self.source[start : self.at]):
                self.doubts.append("a line break in a substitution after a heredoc")
            if word:
                if operator in ("<<", "<<-"):
                    if UNKNOWN in word.text:
                        self.doubts.append("a heredoc delimiter with an expansion")
                    heredocs.append(Heredoc(word.text, operator == "<<-", word.quoted))
                elif not operator:
                    words.append(word)
                operator = ""
            elif self.starts("(") and not (words or operator or grouped):
                self.at += 1
                if self.starts("("):
                    self.doubts.append("parentheses")
                self.script(")", heredocs)
                grouped = True
            elif redirection := self.take(MODELLED.redirection):
                if operator:
                    self.doubts.append("a redirection without a target")
                last = words[-1] if words else Word(quoted=True)
                adjoins = self.source[self.at - len(redirection) - 1].strip() != ""
                if adjoins and not last.quoted and DESCRIPTOR_RE.fullmatch(last.text):
                    words.pop()
                    if not re.fullmatch(r"\d{1,3}", last.text):
                        self.doubts.append("a descriptor that may be a word")
                operator = redirection
            else:
                if operator:
                    self.doubts.append("a redirection without a target")
                if words:
                    self.commands.append(words)
                    if grouped:
                        self.doubts.append("a word after a parenthesis")
                words, operator, grouped = [], "", False
                if self.starts("\n"):
                    self.at += 1
                    for heredoc in heredocs:
                        self.body(heredoc)
                    heredocs.clear()
                elif self.starts(")"):
                    self.at += 1
                    if closer:
                        break
                    self.doubts.append("parentheses")
                elif self.starts("("):
                    self.at += 1
                    self.doubts.append("parentheses")
                elif not self.take(MODELLED.separator):
                    if closer:
                        self.unclosed("an open parenthesis")
                    break
        if heredocs and pending is None:
            self.doubts.append("an open heredoc")

    def word(self) -> Word | None:
        """The next word, or None before anything that is not one."""
        word: Word | None = None
        while self.at < len(self.source):
            char = self.source[self.at]
            if self.starts("\\\n"):
                if not SAFE_JOIN_RE.fullmatch(self.source, max(self.at - 1, 0), self.at + 3):
                    self.doubts.append("a line break inside an operator")
                self.at += 2
            elif char in " \t":
                self.at += 1
                if word:
                    break
            elif char == "#" and not word:
                end = self.source.find("\n", self.at)
                self.at = end if end >= 0 else len(self.source)
            elif char in "\n;&|()" or (char in "<>" and not self.starts("<(", ">(")):
                break
            else:
                word = word or Word()
                self.piece(word, char)
        if word and word.text in ("{", "{}", "["):
            word.open = False
        return word

    def piece(self, word: Word, char: str) -> None:
        if char in "<>":
            self.at += 2
            self.script(")")
            word.text += UNKNOWN
        elif self.starts("'", "$'"):
            start = self.source.index("'", self.at) + 1
            end = self.source.find("'", start)
            if end < 0:
                return self.unclosed("an open quote")
            text = self.source[start:end]
            if char == "$" and "\\" in text:
                self.doubts.append("an escape in `$'...'`")
            word.text += text
            word.quoted = True
            self.at = end + 1
        elif self.starts('"', '$"'):
            start = self.at
            self.at += 1 + (char == "$")
            word.text += self.string('"')
            word.quoted = True
            word.open |= bool(LIST_RE.search(self.source, start, self.at))
        elif char == "\\":
            word.text += self.source[self.at + 1 : self.at + 2]
            word.quoted = True
            self.at += 2
        elif char in "$`":
            text = self.expansion()
            word.text += text
            word.open |= text == UNKNOWN
        else:
            text = self.take(WORD_RE)
            word.text += text
            word.open |= bool(PATTERN_RE.search(text))
        return None

    def string(self, closer: str = "") -> str:
        """Text in which only expansions and a few escapes are special."""
        out: list[str] = []
        while self.at < len(self.source):
            char = self.source[self.at]
            if char == closer:
                self.at += 1
                return "".join(out)
            if char == "\\":
                escaped = self.source[self.at + 1 : self.at + 2]
                self.at += 2
                if escaped == "\n" and out[-1:] == ["$"]:
                    self.doubts.append("a line break after `$`")
                if escaped != "\n":
                    out.append(escaped if escaped in ("$", "`", "\\", closer) else char + escaped)
            elif char in "$`":
                out.append(self.expansion())
            else:
                out.append(self.take(STRING_RE))
        if closer:
            self.unclosed("an open quote")
        return "".join(out)

    def expansion(self) -> str:
        """Read past `$` or a backtick; the code inside joins the commands."""
        if taken := self.take(MODELLED.expansion):
            if assigned := ASSIGNING_RE.match(taken):
                check_name(assigned[1], self.doubts)
            return "0" if NUMBER_RE.fullmatch(taken) else UNKNOWN
        if self.starts("`"):
            body = self.take(BACKTICKS_RE)
            if not body:
                self.unclosed("an open backtick")
            elif "\\" in body:
                self.doubts.append("an escape inside backticks")
            else:
                self.nested(body[1:-1]).script()
        elif self.starts("$((", "$[", "${"):
            self.doubts.append("an expansion with a pattern, a quote or a nested one in it")
            self.at += 2
        elif self.starts("$("):
            self.at += 2
            self.script(")")
        else:
            self.at += 1
            return "$"
        return UNKNOWN

    def nested(self, source: str) -> ShellReader:
        reader = ShellReader(source)
        reader.commands, reader.doubts = self.commands, self.doubts
        return reader

    def body(self, heredoc: Heredoc) -> None:
        """Read past a heredoc body, for the expansions in it."""
        lines: list[str] = []
        while self.at < len(self.source):
            end = self.source.find("\n", self.at)
            end = end if end >= 0 else len(self.source)
            line = self.source[self.at : end]
            self.at = end + 1
            if heredoc.strips_tabs:
                line = line.lstrip("\t")
            if line == heredoc.delimiter:
                break
            lines.append(line)
        else:
            self.unclosed("an open heredoc")
        body = "\n".join(lines)
        if not heredoc.literal:
            if JOINED_RE.search(body):
                self.doubts.append("a continued line in a heredoc")
            self.nested(body).string()


def read_command(command: str) -> Reading:
    """The simple commands a shell would run, those inside substitutions included.

    Comments, redirections and heredoc bodies are gone. The commands are all there
    is only when there are no doubts.
    """
    reader = ShellReader(command.replace("\0", ""))
    try:
        reader.script()
    except RecursionError:
        reader.doubts.append("the depth of nesting")
    return Reading(reader.commands, reader.doubts)


def verb_of(words: list[Word], doubts: list[str], scripts: list[str]) -> tuple[str, ...]:
    """The program and its subcommand.

    What else the command may run goes to doubts, and to scripts if its text is known.
    """
    words = list(words)
    while words and not words[0].quoted and words[0].text in MODELLED.keywords:
        del words[0]
    if words and words[0].text == "for" and not words[0].quoted:
        check_name(words[1].text if len(words) > 1 else "", doubts)
        if len(words) > 2 and words[2].text != "in":
            doubts.append("`for` without `in`")
        return ()
    check_variables(words, doubts)
    while words and (own := MODELLED.wrappers.get(words[0].text)):
        del words[0]
        if own is ASSIGNMENT_RE:
            # Not assignments of the shell, so an open one may be several words.
            if any(word.open for word in words):
                doubts.append("an argument of `env`")
            check_variables(words, doubts)
        while words and not words[0].open and own.match(words[0].text):
            del words[0]
    if not words:
        return ()
    path = words[0].text
    name = path.rsplit("/", 1)[-1]
    if UNKNOWN in path or words[0].open:
        doubts.append("a program name with an expansion")
        return ()
    arguments = words[1:]
    if name in ("git", "gh"):
        return subcommand(name, arguments, doubts, scripts)
    if name not in MODELLED.programs or ("/" in path and not SYSTEM_DIRECTORY_RE.match(path)):
        doubts.append(f"`{path}`")
    if name in ("export", "read"):
        for argument in arguments:
            check_name(argument.text, doubts)
            check_variables([argument], doubts)
    if name in ("[", "test"):
        arguments = operators_of(arguments)
    elif name == "printf":
        # Only what comes first can be an option.
        arguments = arguments[:1]
    elif name == "set" and "--" in (texts := [word.text for word in arguments]):
        arguments = arguments[: texts.index("--")]
    check_arguments(name, arguments, doubts)
    return (name,)


def check_name(variable: str, doubts: list[str]) -> None:
    if LIVE_VARIABLE_RE.fullmatch(variable):
        doubts.append(f"`{variable}`")


def check_variables(words: list[Word], doubts: list[str]) -> None:
    """Take the assignments off the front."""
    while words and (assigned := ASSIGNMENT_RE.match(words[0].text)):
        value = words[0].text[assigned.end() :]
        is_number = value.isdigit() and assigned[1] != "IFS"
        if value not in IDLE_VALUES and not is_number:
            check_name(assigned[1], doubts)
        del words[0]


def check_arguments(name: str, arguments: list[Word], doubts: list[str]) -> None:
    """Every argument has to be a known one if any could run something."""
    harmless = MODELLED.arguments.get(name)
    if not harmless:
        return
    for argument in arguments:
        # The value of an assignment is not split.
        is_whole = not argument.open or (name == "export" and "=" in argument.text)
        if not is_whole or not harmless.fullmatch(argument.text):
            doubts.append(f"an argument of `{name}`")


def operators_of(arguments: list[Word]) -> list[Word]:
    """Drop the operands that cannot be taken for an operator, whatever they are."""
    words = [word for word in arguments if word.text not in ("!", "]")]
    if any(word.open for word in words):
        return words
    if len(words) == 1:
        return []
    if len(words) == 2:
        return words[:1]
    if len(words) == 3 and COMPARISON_RE.fullmatch(words[1].text):
        return []
    return words


def subcommand(
    name: str, arguments: list[Word], doubts: list[str], scripts: list[str]
) -> tuple[str, ...]:
    with_value = GIT_VALUE_OPTIONS if name == "git" else GH_VALUE_OPTIONS
    flag = GIT_FLAG_RE if name == "git" else GH_FLAG_RE
    options, rest = split_options(arguments, with_value)
    if name == "gh" and rest:
        # gh takes the same options between the two words of a subcommand.
        more, others = split_options(rest[1:], with_value)
        options, rest = options + more, rest[:1] + others
    for at, option in enumerate(options):
        key, _, value = option.text.partition("=")
        is_safe = (value in IDLE_VALUES and UNKNOWN not in key) or MODELLED.settings.fullmatch(key)
        before = options[at - 1].text if at else ""
        is_value = before in with_value
        is_unclear = option.open or (not is_value and UNKNOWN in key)
        is_unclear |= not (is_value or option.text in with_value or flag.fullmatch(option.text))
        if is_unclear or key == "--config-env" or (before == "-c" and not is_safe):
            doubts.append(f"an option before the subcommand of `{name}`")
    if not rest:
        return (name,)
    verb = (name, *(word.text for word in rest[:2]))
    if verb not in CHANGING:
        verb = verb[:2]
    if verb in CHANGING and len(rest) >= len(verb) and rest[len(verb) - 1].text in HELP_FLAGS:
        return (name, *HELP_FLAGS[:1])
    if verb[:2] == ("gh", "repo") and any(PUSH_OPTION_RE.fullmatch(word.text) for word in rest):
        verb = (*verb, *(word.text for word in rest[1:2]), "push")
    if verb in PUBLISHING:
        return verb
    known = MODELLED.git if name == "git" else MODELLED.gh
    has_group = verb[1] in ("pr", "repo", "stack") and len(rest) > 1
    if verb[1] not in known or (has_group and UNKNOWN in rest[1].text):
        doubts.append(f"`{' '.join(verb).replace(UNKNOWN, '$')}`")
    rest = rest[1:]
    if verb == ("git", "config"):
        check_settings(rest, doubts)
    elif verb == ("git", "rebase"):
        rest = without_exec(rest, doubts, scripts)
    elif verb == ("git", "lfs"):
        # Its clone hands its options to `git clone`, the others run nothing.
        rest = rest[:1]
    if name == "git" and any("ext::" in word.text for word in rest):
        doubts.append("`ext::`")
    check_arguments(" ".join(verb[:2]), rest, doubts)
    return verb


def split_options(words: list[Word], with_value: frozenset[str]) -> tuple[list[Word], list[Word]]:
    at = 0
    while at < len(words) and words[at].text.startswith("-"):
        at += 1 + (words[at].text in with_value)
    return words[:at], words[at:]


def check_settings(words: list[Word], doubts: list[str]) -> None:
    """`git config` that only reads, or writes a setting git never runs, is harmless."""
    keys = [word.text for word in words if not word.text.startswith("-")]
    reads = any(re.match(r"--(?:get|list)|-l\Z", word.text) for word in words[:1])
    if not reads and not (keys and MODELLED.settings.fullmatch(keys[0])):
        doubts.append("`git config`")


def without_exec(words: list[Word], doubts: list[str], scripts: list[str]) -> list[Word]:
    """`git rebase --exec` hands its value to a shell."""
    others: list[Word] = []
    values: list[Word] = []
    is_value = False
    for word in words:
        if is_value:
            values.append(word)
        elif word.text.startswith("--exec="):
            values.append(Word(word.text[len("--exec=") :], open=word.open))
        elif word.text not in ("--exec", "-x"):
            others.append(word)
        is_value = not is_value and word.text in ("--exec", "-x")
    if any(value.open or UNKNOWN in value.text for value in values):
        doubts.append("`git rebase --exec` with an expansion")
    scripts.extend(value.text for value in values)
    return others


def mentions(command: str, verbs: Verbs) -> bool:
    """Whether every word of one of the verbs is in the text, mostly in whatever order."""
    decoded = ESCAPE_RE.sub(unescaped, command)
    text = "\n".join([command, *(QUOTING_RE.sub("", form) for form in (command, decoded))])
    words = {word: re.search(rf"\b{word}\b", text, re.I) for verb in verbs for word in verb}
    # `new` is too common a word to count wherever it is.
    return any(
        any(in_order(verb, line) for line in text.split("\n"))
        if "new" in verb
        else all(words[word] for word in verb)
        for verb in verbs
    )


def in_order(words: tuple[str, ...], line: str) -> bool:
    # One pattern with `.*` between the words takes minutes on a long line.
    at = 0
    for word in words:
        found = re.compile(rf"\b{word}\b", re.I).search(line, at)
        if not found:
            return False
        at = found.end()
    return True


def unescaped(found: re.Match[str]) -> str:
    code = found[1] or found[2] or found[3]
    number = int(code, 16) if code else int(found[4], 8) if found[4] else 32
    return chr(number) if number < 0x110000 else " "


def invokes(command: str, verbs: Verbs) -> tuple[Answer, str]:
    """Whether the command runs one of the verbs, and the doubt when that is unsure."""
    found = False
    is_read = True
    doubts: list[str] = []
    scripts = [command]
    while scripts:
        reading = read_command(scripts.pop())
        doubts += reading.doubts
        is_read &= not reading.doubts
        for words in reading.commands:
            found |= verb_of(words, doubts, scripts) in verbs
    if found and is_read:
        return Answer.YES, ""
    if doubts and (found or mentions(command.replace("\0", ""), verbs)):
        return Answer.UNSURE, doubts[0]
    return Answer.NO, ""


def named_places(command: str, cwd: str) -> list[str]:
    """The directories whose path stands in the command, whether or not it goes there."""
    text = command.replace("\0", "").replace("\\\n", "")
    values = {"HOME": [os.path.expanduser("~")]}
    for name, value in SETTING_RE.findall(text):
        values.setdefault(name, []).append(unquoted(value))
    paths = [path for written in PLACE_RE.findall(text) for path in filled(written, values)]
    found = dict.fromkeys(os.path.join(cwd, with_home(path)) for path in paths)
    return [place for place in found if can_enter(place)][:PLACES_LIMIT]


def filled(written: str, values: dict[str, list[str]]) -> list[str]:
    """The path with every value that the command itself writes out for a variable in it."""
    # Every second piece is the name of a variable.
    pieces = VARIABLE_RE.split(unquoted(written))
    options = [values.get(piece, []) if at % 2 else [piece] for at, piece in enumerate(pieces)]
    return list(map("".join, itertools.islice(itertools.product(*options), PLACES_LIMIT)))


def unquoted(written: str) -> str:
    return re.sub(r"\\(.)|[\"']", r"\1", written)


def with_home(path: str) -> str:
    try:
        return os.path.expanduser(path)
    except ValueError:
        # No user has such a name.
        return path


def can_enter(place: str) -> bool:
    return os.path.isdir(place) and os.access(place, os.X_OK)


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
    """The repository to judge, or None where there is none."""
    args = ["rev-parse", "--show-toplevel"]
    done = run_git(args, cwd)
    if done.returncode == 0:
        return done.stdout.strip()
    if "must be run in a work tree" in done.stderr:
        directory = git(["rev-parse", "--absolute-git-dir"], cwd)
        return os.path.dirname(directory) if os.path.basename(directory) == ".git" else directory
    if "not a git repository" in done.stderr:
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
    answer, doubt = invokes(request.command, PUBLISHING if request.before else CHANGING)
    if answer is Answer.NO:
        return 0
    whole_stack = request.before and invokes(request.command, STACK_PUBLISHING)[0] is not Answer.NO
    if request.cwd is None:
        return not_judged("could not read the hook input: cwd is not a path", request.before)

    named = named_places(request.command, request.cwd) if request.before else []
    places = [request.cwd, *named]
    # The session's directory may be gone, as that of a removed worktree.
    if not can_enter(request.cwd) and (named or not request.before):
        places = named
    seen: set[str | None] = set()
    reports: list[str] = []
    for place in places:
        try:
            root = repo_root(place)
            if root is None or root in seen:
                continue
            found = reports_for(root, whole_stack, request.before)
            is_bare = git(["rev-parse", "--is-inside-work-tree"], root) == "false"
        except GitFailedError as error:
            if place == request.cwd:
                return not_judged(f"could not inspect the repository: {error}", request.before)
            continue
        seen.add(root)
        if found and is_bare:
            reports.append(
                f"In `{root}`, which has no work tree (get one with `git worktree add <path> "
                "<branch>` and run the repair there):"
            )
        elif found and place != request.cwd:
            reports.append(f"In `{root}` (run the repair there):")
        reports += found
    if not reports:
        return 0

    if request.before:
        what = "the stack" if whole_stack else "the branch"
        blocked = "trailer-guard blocked this command: "
        if answer is Answer.YES:
            blocked += (
                f"it would publish {what} with the defects below. Repair first, then run it again."
            )
        else:
            blocked += (
                "it mentions publishing, and the guard could not read one part of it: "
                f"{doubt[:80]}.\n"
                "Repair the defects below, and it will pass. Or write it in a simpler way: a "
                "publishing command in a call of its own, without a wrapper, a script or a "
                "function, and a text that only names one in a file."
            )
        reports.insert(0, blocked)
    print("\n\n".join(reports), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
