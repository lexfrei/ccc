#!/bin/bash
INPUT=$(cat)
FILE=$(echo "$INPUT" | jq -r '.tool_input.file_path // empty')

# Only .go files
[[ -z "$FILE" || "$FILE" != *.go ]] && exit 0

# Physical, like the toplevel git prints, so every path below compares in one form;
# go then finds go.mod and go.work through a symlink from outside the module too
DIR=$(cd -P "$(dirname "$FILE")" 2>/dev/null && pwd) || exit 0

# Find repo root
ROOT=$(git -C "$DIR" rev-parse --show-toplevel 2>/dev/null) || exit 0

# Skip if no golangci-lint config
[[ -f "$ROOT/.golangci.yml" || -f "$ROOT/.golangci.yaml" || -f "$ROOT/.golangci.toml" || -f "$ROOT/.golangci.json" ]] || exit 0

JSON_FILE=$(mktemp) || exit 0
trap 'rm -f "$JSON_FILE"' EXIT

{ IFS= read -r MOD; IFS= read -r WORK; } < <(cd "$DIR" && go env GOMOD GOWORK 2>/dev/null)
MODDIR=$ROOT
[[ -f "$MOD" ]] && MODDIR=$(dirname "$MOD")

# A literal directory bypasses the skip rules go applies to the root of "./<dir>/...",
# so apply them here, ported from MatchDirs, InDir and IgnorePatterns in
# cmd/go/internal/search: skip a directory named testdata or starting with "." or "_"
# (never the module or git root), and one that a go.mod ignore path covers once both
# are normalized to "/p/" ("./p" is a prefix of its path in the module, any other p may
# occur anywhere in it). go judges a pattern root by the name file_path gives it,
# cleaned of "." and "..", symlinks included, when that path lies under the toplevel;
# bash's logical cd cleans by text the same way.
NAMED=$(cd -L "${FILE%/*}" 2>/dev/null && pwd -L)
[[ $NAMED == "$ROOT" || $NAMED == "$ROOT"/* ]] || NAMED=$DIR
# InDir: the path in the module as named, else as resolved ($DIR is always inside it)
REL=${DIR#"$MODDIR"}
[[ $NAMED == "$MODDIR" || $NAMED == "$MODDIR"/* ]] && REL=${NAMED#"$MODDIR"}
BASE=${NAMED##*/}
[[ -n "$REL" && $NAMED != "$ROOT" && ( $BASE == testdata || $BASE == [._]* ) ]] && exit 0
if [[ -f "$MOD" ]]; then
  IN=${REL:-/.}/
  while IFS= read -r IGN; do
    PAT=${IGN#./}
    PAT=/${PAT#/}
    PAT=${PAT%/}/
    [[ $IGN == ./* && $IN == "$PAT"* ]] && exit 0
    [[ $IGN != ./* && $IN == *"$PAT"* ]] && exit 0
  done < <(cd "$MODDIR" && go mod edit -json 2>/dev/null | jq -r '.Ignore[]?.Path')
fi

# A module that go.work does not use cannot load in workspace mode; lint it on its
# own. go list -m prints the directory of every module the workspace uses.
if [[ $WORK == /* && -f $WORK && -f $MOD ]] && USED=$(cd "$DIR" && go list -m -f '{{.Dir}}' 2>/dev/null) &&
  ! grep -qxF "$MODDIR" <<<"$USED"; then
  WORK=""
  export GOWORK=off
fi

# Run from the toplevel unless the module or workspace sits below it and cannot
# load from there. The working directory picks the config and is the base of
# relative-path-mode wd, gitroot and new-from-rev.
BASEDIR=$MODDIR
[[ $WORK == /* && -f $WORK ]] && BASEDIR=$(dirname "$WORK")
RUNDIR=$ROOT
[[ $BASEDIR == "$ROOT"/* ]] && RUNDIR=$BASEDIR
# JSON goes to a file: golangci-lint also prints its text stats to stdout.
# No --allow-parallel-runners: several cold runs at once can exhaust memory.
# Another run holding the $TMPDIR lock past golangci-lint's 5 s wait surfaces below as exit 3.
# Only the file's own package, no "/...": an edit at the module root must not lint the whole tree.
LINT_ERR=$(cd "$RUNDIR" && golangci-lint run --issues-exit-code 0 --output.json.path "$JSON_FILE" "$DIR" 2>&1 >/dev/null)
RC=$?

# Exit 5: no Go package to analyze, e.g. the file is outside any Go module
[[ $RC -eq 5 ]] && exit 0

# Format as "file:line:col linter: message"; -n with input fails on an empty file.
# Parse before judging RC: exit 7 still writes the report; it may hold issues or be empty.
BAD_REPORT=""
ISSUES=$(jq -rn 'input | (.Issues // [])[] | "\(.Pos.Filename):\(.Pos.Line):\(.Pos.Column) \(.FromLinter): \(.Text)"' "$JSON_FILE" 2>/dev/null) || BAD_REPORT=1

# A directory whose files build tags all exclude is exit 7 with go's own message, not exit 5
[[ $RC -eq 7 && -z "$ISSUES" ]] && grep -qF "build constraints exclude all Go files in $DIR" <<<"$LINT_ERR" && exit 0

CONTEXT=""
[[ -n "$ISSUES" ]] && CONTEXT="golangci-lint found issues:
$ISSUES
"
[[ $RC -ne 0 || -n "$BAD_REPORT" ]] && CONTEXT+="golangci-lint failed (exit $RC) on $DIR:
$(tail -n 3 <<<"$LINT_ERR")"

[[ -z "$CONTEXT" ]] && exit 0
jq -n --arg ctx "$CONTEXT" '{
  hookSpecificOutput: {
    hookEventName: "PostToolUse",
    additionalContext: $ctx
  }
}'
exit 0
