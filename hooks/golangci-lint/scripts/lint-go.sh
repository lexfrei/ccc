#!/bin/bash
INPUT=$(cat)
FILE=$(echo "$INPUT" | jq -r '.tool_input.file_path // empty')

# Only .go files
[[ -z "$FILE" || "$FILE" != *.go ]] && exit 0

# Find repo root
ROOT=$(git -C "$(dirname "$FILE")" rev-parse --show-toplevel 2>/dev/null) || exit 0

# Skip if no golangci-lint config
[[ -f "$ROOT/.golangci.yml" || -f "$ROOT/.golangci.yaml" || -f "$ROOT/.golangci.toml" || -f "$ROOT/.golangci.json" ]] || exit 0

JSON_FILE=$(mktemp) || exit 0
trap 'rm -f "$JSON_FILE"' EXIT

# JSON goes to a file: golangci-lint also prints its text stats to stdout.
# No --allow-parallel-runners: several cold runs at once can exhaust memory.
# Another run holding the $TMPDIR lock past golangci-lint's 5 s wait surfaces below as exit 3.
PKG="./$(dirname "${FILE#"$ROOT"/}")/..."
LINT_ERR=$(cd "$ROOT" && golangci-lint run --issues-exit-code 0 --output.json.path "$JSON_FILE" "$PKG" 2>&1 >/dev/null)
RC=$?

# Exit 5: no Go files left to analyze in the package (build tags, run.tests)
[[ $RC -eq 5 ]] && exit 0

# Format as "file:line:col linter: message"; -n with input fails on an empty file.
# Parse before judging RC: exit 7 still writes the report; it may hold issues or be empty.
BAD_REPORT=""
ISSUES=$(jq -rn 'input | (.Issues // [])[] | "\(.Pos.Filename):\(.Pos.Line):\(.Pos.Column) \(.FromLinter): \(.Text)"' "$JSON_FILE" 2>/dev/null) || BAD_REPORT=1

CONTEXT=""
[[ -n "$ISSUES" ]] && CONTEXT="golangci-lint found issues:
$ISSUES
"
[[ $RC -ne 0 || -n "$BAD_REPORT" ]] && CONTEXT+="golangci-lint failed (exit $RC) on $PKG:
$(tail -n 3 <<<"$LINT_ERR")"

[[ -z "$CONTEXT" ]] && exit 0
jq -n --arg ctx "$CONTEXT" '{
  hookSpecificOutput: {
    hookEventName: "PostToolUse",
    additionalContext: $ctx
  }
}'
exit 0
