# trailer-guard

Guards the trailers of your own commits before CI or a reviewer does. It catches two things: a commit that lost its `Signed-off-by` and a commit carrying a `Claude-Session:` line. It reports them after a command that writes, moves or publishes commits, and blocks commands that would publish the branch while they remain.

## Why these two

Rewriting a commit message replaces it whole, so any path that supplies fresh text (`commit --amend -m`, a rebase reword, a prepared file) drops the sign-off silently, and the failure surfaces in a DCO check hours later. The same paths are where a harness slips a session URL into the message as a trailer, and nothing in git objects to it.

## How it works

One script, two hook events. As a `PostToolUse` hook it runs after a `Bash` tool call that can change what the guard would say — `git commit`, `merge`, `rebase`, `cherry-pick`, `revert`, `am`, `reset`, `checkout`, `switch`, `pull`, `filter-branch`, `gh stack rebase`, and everything the `PreToolUse` arm blocks — inspects the commits the current branch added over its base, and reports defects so the model sees them at once. A read is not one of them: `git log`, `git status` and `git diff` cannot change the answer, and firing after them repeats a standing report once per command until the commit is repaired, which buries it. Only a command that the guard cannot read for certain and that mentions one on the list, such as `make && git log --grep reset`, counts as if it ran it. The cost is that a rewrite by some other route — a script, an editor-driven rebase — is not noticed until the next command that is on the list; the `PreToolUse` arm still reads the commits themselves before a publishing command it recognizes. As a `PreToolUse` hook it runs before `git push`, `git send-email`, `git send-pack`, `git imap-send`, `git subtree push`, `git svn dcommit`, `git svn set-tree`, `git svn commit-diff`, `git p4 submit`, `git http-push`, `git cvsexportcommit`, `gh pr create` (or `new`), `gh pr ready`, `gh pr merge`, `gh stack submit`, `gh stack sync`, `gh stack push`, `gh stack merge`, `gh stack link`, `gh repo create` (or `new`) with `--push`, and `gh skill publish`, which pushes what the remote lacks, and denies the command while defects remain. Amend, rebase, status, log and `gh stack rebase` are not blocked over defects, so the guard does not stand between you and the fix. `git format-patch` and `git request-pull` are not blocked either: they write to a file or to stdout and send nothing anywhere, and neither is `git lfs push`, which uploads blobs rather than commits, so no trailer travels with it. `gh release create`, `gh repo sync`, `gh repo create` without `--push` and `git bundle` are not blocked for the same reason: they send no commits of yours. `git send-email --dry-run` is blocked along with the rest, the same way `git push --dry-run` is. What the line runs is what counts, not what it mentions, as long as the guard can read the line for certain. See [What the guard promises and what it understands](#what-the-guard-promises-and-what-it-understands). Both events fire on the result rather than on the shape of the command, which covers every rewrite mechanism, including ones not invented yet.

Four decisions keep it quiet in the right places.

- A trailer is a line that starts with its name and a colon, in any letter case and in any paragraph of the message. For `Claude-Session` an ASCII control byte other than a tab starts a new line as a line feed does; a sign-off also needs an address in angle brackets. Prose that merely mentions `Signed-off-by` is not a sign-off, and prose that mentions `Claude-Session` is not a defect. Git itself looks for trailers only in the last paragraph, but a session URL one paragraph higher is published just the same.
- Only your own commits are judged, meaning those whose author email matches `user.email` as resolved in that repository. A cherry-pick or a co-author's commit on the same branch is not your message to rewrite. Without a configured identity every commit is judged.
- The sign-off check speaks up only when the upstream base already carries `Signed-off-by` trailers. The `Claude-Session` check applies everywhere, since a session URL is never valid in a commit message.
- The branch is judged against its base, never against `@{upstream}`. A branch tracks itself on the remote, so a defective commit that has already been pushed would land inside the base and the guard would report clean on the very branch that is red in CI. The base is the integration branch unless the branch sits on another local branch, see below.

When the guard cannot judge a command, it refuses it instead of letting it through. There are three such cases.

- The hook input cannot be read: it is not JSON, or a field the guard needs (`tool_name`, `hook_event_name`, `tool_input`, `tool_input.command`) is missing or has the wrong type, or the event is neither `PreToolUse` nor `PostToolUse`. The guard then does not know what the command is, so it refuses any Bash call, not only a push. Only a bad `cwd` is different: it matters for the commands the guard has to judge. If Claude Code changes its hook input format in such a way, every Bash call is refused until the plugin is updated or disabled.
- `git` cannot be started, runs longer than 10 seconds, or fails with an error, while the command is one the guard has to judge. Only a failure in the session's repository counts; another one that the command names is skipped. Other commands never get as far as calling `git`, so they run as usual. A directory without a repository, a repository without commits, and a missing `origin` or `user.email` are normal answers, not failures.
- The hook itself fails or runs out of its 15 seconds. The `PreToolUse` hook sets `onFailure` to `block`, which needs Claude Code v2.1.295 or later; before that version such a failure lets the command run. This also covers a missing `python3`: every Bash call is refused until it is installed.

The refusal says what went wrong. To turn the guard off, run `claude plugin disable trailer-guard@claude-code-companions` in a terminal outside the session and restart the session. `PostToolUse` runs after the command and cannot stop it, so there the guard reports that the trailers were not checked.

Settings of yours that change what `git log` prints, such as `log.showSignature` or an output encoding, do not change the answer.

On a hit it lists the offending commits with one repair recipe: a `git rebase <base> --exec` line that, for each commit whose author email is yours, drops the `Claude-Session:` lines and moves your sign-off to the end of the trailers, adding it where it is missing, so that each of these commits carries your sign-off exactly once. Other trailers, including `Assisted-by:` and other people's sign-offs, are left untouched. Control bytes other than tabs in these messages become line breaks. Other authors' commits pass through the rebase untouched; a plain `git rebase --signoff` would have signed them off in your name. Rewritten commits lose their original GPG signatures and are re-signed only when `commit.gpgsign` is set or `--gpg-sign` is passed.

## What the guard promises and what it understands

The guard catches a publish made by oversight, in commands written the way people and agents usually write them, and is no protection against somebody who wants to get around it. It reads the command without running it and answers in one of two ways.

- The command is read for certain. Then what it runs decides: `git push` is refused while defects remain, and `git commit --message "stop git push"` or `grep "git push" README.md` is not.
- The reading is not certain. Then a mention decides: if the text has the words of a guarded command in it, such as `git` and `push`, together or apart, the command is refused while defects remain, and the message says what stood in the way. Without a mention it runs.

Where there are no defects, neither of them refuses anything.

A command is read for certain only when it is made of nothing but the following. The list is `MODELLED` in `scripts/trailer_guard.py`.

- Quotes, escapes, comments, lines continued with a backslash, redirections, here-strings and heredocs.
- `;`, `&`, `&&`, `||`, pipes, groups in `( )` and `{ }`, `if`, `for`, `while` and `until`.
- `$(...)`, `<(...)` and backticks, whose code is read as well. `$name`, `${name}` with an operator such as `:-` or `%` and plain text after it, and `$((...))` with nothing but numbers and operators inside.
- Programs that never run the text they are given, such as `echo`, `cat`, `grep`, `cd` or `test`, and those commands of `git` and `gh` of which the same is true. The value of `git rebase --exec` is read as a command.
- `command`, `env`, `exec`, `nohup`, `time` and `timeout` in front of a command, with no more than a duration, `-p`, `--foreground`, `--preserve-status` or variables of their own.

Everything else makes the reading uncertain. The cases you are most likely to meet:

- A program that runs text or another program: `bash -c`, `eval`, `ssh`, `source`, `xargs`, `trap`, `python3`, `sed`, `find`, `sudo`. So does any program or script that is not on the list.
- A name that is only known when the command runs: `$tool push`, `$(which git) push`, `git $command`.
- A function, defined or called, an array, `case`, `[[ ]]`, `(( ))`, a backslash inside backticks or inside `$'...'`, a quote or a heredoc that is left open.
- An option before the subcommand of `git` that the guard does not know, or an unquoted variable there: write `git -C "$dir" status`, not `git -C $dir status`. Where an option can run a command, as in `git fetch`, `git grep`, `git rebase` or `printf`, so does an argument that is a variable or an option the guard does not know. For `gh` it is any option but `--repo` before the subcommand.
- A setting or a variable that may change what runs, such as an alias, `core.pager`, `GIT_EDITOR` or `PATH`. The settings that are safe are in the same list.

The refusal goes away once the commits are repaired, and the repair commands above and below are always read for certain. In the logs of the work on this repository, with 7132 commands in them, 212 would be refused on a branch with defects only because they are not certain and mention a publish. 161 of those are `python3` programs with such a mention in them, mostly tests and measurements of this very guard.

If a command publishes nothing and cannot wait, write it so that it can be read: put a wrapped or generated command in a call of its own, and a text that names the publishing command in a file.

Before a publish the guard judges the repository of the session and every other one whose path is written out in the command as a directory: after `cd`, `pushd`, `-C`, `--git-dir`, `--work-tree` or `--source` (`-s`) of `gh repo create`, or in a variable that the same command sets to a path and uses there. A relative path starts at the directory of the session. `~`, `$HOME` and `${HOME}` are filled in after one of these words. It makes no difference whether the command goes there at all, in what order, where the publish runs, or whether the path stands in a quoted text: a defect in any of these repositories blocks the command, and the report names the repository if it is not the session's. So a defect in the session's repository holds up a publish from another directory as well. A path that leads to no directory or to no repository is skipped, one to the `.git` file of a linked worktree included, and so is the session's directory if it is gone and the command names another. The report after a command is always about the directory of the session.

What stays outside:

- A command written only to get past the guard. Such forms are listed here when they become known, and are not fixed.
- A publish the text does not mention. `make release`, a script on disk, a `git` alias, or `$tool push` with `tool=git` set in an earlier call goes through. In a test with generated commands all 281 that publish this way and name no guarded command went through; of the 2606 that do name one, none did.
- A defect in another repository whose path is not written out. The guard is no shell and does not work a path out, so it misses one that comes from:
  - a loop over directories, a parameter expansion such as `${d%/}` or `${DIR:-/x}`, a brace expansion, a pattern, or `$(...)`;
  - a variable made from another one, `$HOME` included, as in `d="$HOME/repo"; cd "$d"`;
  - quoting that takes a shell to undo: a quote or an operator such as `&` or `(` inside a quoted path, escaped quotes in a quoted script, or `$'...'`;
  - an array, `read`, `xargs`, or a variable or a directory left by an earlier call;
  - an earlier directory change in the same command, as in `cd /work && cd repo && git push` or `bash -c 'cd /work; git -C repo push'`;
  - any other place in the command, such as `GIT_DIR=`, the argument of `gh skill publish`, a `--source` that comes after a text with `;`, `&` or `|` in it, or the working directory given to a `python3` program.
- More than 32 other directories in one command.
- What the command itself does before it publishes. The guard looks at the commits that are there when the command starts, so when a commit or a switch to another branch and `&& git push` are on one line, it does not see the new commit or the other branch. The report after the command does.
- Another branch named in the push. `git push origin other` is judged by the branch that is checked out.
- A publish that git starts by a made-up name, as `git merge --strategy push` does.
- Files the command writes. `git push` written to `.git/hooks/pre-commit` or `.git/config` by a program that is read for certain, such as `echo`, runs later, and the guard does not follow it.
- What a command will do. `false && git push` and `git push origin --help` are refused although they publish nothing. Only a guarded command with `--help` or `-h` right after it counts as a request for help.

## Stacked branches

A branch that sits on another local branch, whether a native GitHub stack (`gh stack`) or a hand-chained set of PRs, is judged from that branch's tip rather than from the integration branch. Without this, a defective commit on `part-1` would block pushing `part-2`, and the repair recipe run from `part-2` would rewrite `part-1`'s commits inside `part-2`, so the two branches would diverge and the stack would no longer sync. The same rule keeps a squash-merged parent out of scope: its commits never reach the integration branch, but they stay behind the parent's tip until you rebase.

The base is resolved in a fixed order, and never by trying candidates until one produces commits.

1. `git config branch.<name>.trailerGuardBase <revision>`, if set for the current branch. The base is the merge-base of HEAD and that revision. A value that does not resolve is ignored rather than trusted, so a typo cannot switch the guard off. The key is per branch because a repo-wide value fits one layer of a stack only, and pointed at the parent it would silence the guard on the parent itself.
2. The nearest local branch tip on the branch's first-parent line above the integration fork. A branch pointing at HEAD itself does not count: a parent lies strictly below, otherwise a fresh layer and a backup branch at HEAD would each take the other for its base and both would go quiet. A backup branch you made mid-layer does hide the commits beneath it; delete it or set the override.
3. The integration branch (`origin/HEAD`, else `origin/main` or `origin/master`), which is the non-stacked case.

Only local branches are candidates. A remote-tracking ref would put the branch's own pushed copy on the line, which is the `@{upstream}` hazard again. In a fresh clone where only the upper branch is checked out, create the parent branch locally or set the override. A parent that gained commits after the layer was cut, or was rewritten, leaves the line until the layer is rebased onto it (`gh stack rebase`, `gh stack sync`, or `git rebase <parent>`); until then the branch is judged from the integration fork, as before.

Commands that publish a whole stack (`gh stack submit`, `sync`, `push`, `merge`, `link`) push every branch in it, so before them the guard judges every layer beneath HEAD. A `git push`, and any `gh pr` command that makes one, carries the whole ancestry too, so it judges a lower layer for as long as that layer is on no remote; once the layer is pushed it belongs to its own branch's guard and a defect there no longer holds this branch. Defects in this branch get the usual recipe. Defects in a lower layer are listed under the branch that owns them, with no recipe: switch to that branch, where the guard prints the recipe for exactly those commits, then rebase the branches above it. Layers above HEAD are invisible to the guard, which reads the first-parent line and so only ever looks downwards; `gh stack submit` run from a middle layer publishes the layers above it unjudged, so run stack commands from the top layer.

## Installation

```bash
/plugin marketplace add lexfrei/ccc
/plugin install trailer-guard@claude-code-companions
```

This plugin used to be `dco-guard`; the marketplace records the rename, so an existing installation migrates to the new name on the next start. Requires `python3` on PATH. Nothing needs configuring; `branch.<name>.trailerGuardBase` is optional and described above.

## Tests

```bash
python3 hooks/trailer-guard/scripts/test_trailer_guard.py
```

The tests need `git` 2.34 or later and `ssh-keygen`, for a commit signed with a throwaway key.

Type and style checks, run from `hooks/trailer-guard`:

```bash
uvx mypy --strict scripts/*.py
uvx ruff check --isolated --line-length 100 --select E,F,W,I,B,UP,SIM,RUF,ANN scripts
uvx ruff format --isolated --line-length 100 --check scripts
```
