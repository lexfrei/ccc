# golangci-lint

PostToolUse hook that runs golangci-lint on the package of every Go file Claude Code edits or writes, and hands the result to the model as context. It runs only inside a git repository with a golangci-lint config at its top: `.golangci.yml`, `.golangci.yaml`, `.golangci.toml` or `.golangci.json`.

## What the model sees

- Issues, one per line, as `file:line:col linter: message`.
- A failure line with the last lines of golangci-lint's stderr when the run fails or its JSON report does not parse: a broken config, a missing binary, or another golangci-lint holding the lock in `$TMPDIR` past its 5 s wait. Issues found in the same run are still shown above it.
- Nothing when the package is clean or there is nothing to lint.

## Which package, and from where

The hook lints the edited file's directory only, never the tree below it. golangci-lint runs from the git toplevel, so config lookup, `relative-path-mode` and `new-from-rev` behave as in a manual run there. A go.work, or a go.mod without one, that sits below the toplevel moves the run to its directory, and a module that go.work does not use is linted on its own with `GOWORK=off`.

A direct directory path skips nothing on its own, so the hook applies the rules go uses for `./...`, ported from `cmd/go/internal/search`. A directory named `testdata` or starting with `.` or `_` stays silent, except a module or repository root, and so do go.mod `ignore` paths and a directory whose files build tags all exclude.

The hook does not pass `--allow-parallel-runners`: several cold runs at once can exhaust memory. The hook timeout is 30 s.

## Installation

```bash
/plugin marketplace add lexfrei/ccc
/plugin install golangci-lint@claude-code-companions
```

Requires `golangci-lint` v2, `go`, `git` and `jq` on PATH.

## Tests

```bash
python3 hooks/golangci-lint/scripts/test_lint_go.py
```

The tests need go 1.25 or newer and golangci-lint v2.

## Type checks and linting

The test file passes these commands, run from the plugin directory:

```bash
uvx mypy --strict scripts/*.py
uvx ruff check --isolated --line-length 100 --select E,F,W,I,B,UP,SIM,RUF,ANN scripts
uvx ruff format --isolated --line-length 100 --check scripts
```
