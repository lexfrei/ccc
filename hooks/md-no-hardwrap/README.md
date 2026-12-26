# md-no-hardwrap

PreToolUse hook that blocks a `Write`, `Edit` or `MultiEdit` on a markdown file when the text it supplies contains a paragraph spanning more than one line. The rule is one continuous line per paragraph: the renderer wraps to the viewer's width, and hard wraps baked into the source break narrow viewports.

## What gets blocked

The hook looks at files ending in `.md`, `.markdown`, `.mdx` or `.md.gotmpl`, in any letter case. Two or more consecutive prose lines are a violation. The tool call is refused, and the model sees the line range and the text of up to five offending paragraphs, cut at 160 characters each, with a request to put each one on a single line and retry.

These lines are not prose and end a paragraph: blank lines, headings, setext underlines, list items, blockquotes, table rows that start with `|`, admonition openers (`!!!`, `???`), horizontal rules, lines that consist of an HTML tag, HTML comments and fenced code blocks. Front matter at the top of the text is skipped. A paragraph made only of badge or image rows passes, since a column of shields is the usual README layout.

Only the supplied text is judged, not the file around it. An `Edit` whose text comes from inside a fenced code block, without the fence lines, is therefore judged as prose, and two consecutive lines of code in it can get the edit blocked.

## Input it cannot read

Input that is not JSON, or is JSON of an unexpected shape, passes silently. When stdin is closed or not open for reading, or the JSON is nested too deeply to parse, the hook exits 1 with one line on stderr that names the problem. Claude Code treats that as a non-blocking error, so the tool call goes on through the normal flow.

What happens to bytes that are not valid UTF-8 depends on the Python that runs the hook. Python 3.9 in a UTF-8 locale rejects them, with the same exit 1 and stderr line. Python 3.15, and Python 3.9 in the C locale, escape them, and the input is then judged like any other: a wrapped paragraph is still blocked.

## Installation

```bash
/plugin marketplace add lexfrei/ccc
/plugin install md-no-hardwrap@claude-code-companions
```

Requires `python3` 3.9 or newer on PATH. There is nothing to configure.

## Tests

From the plugin directory:

```bash
python3 scripts/test_check.py
```

## Type checks and linting

The Python files pass these commands, run from the plugin directory:

```bash
uvx mypy --strict scripts/*.py
uvx ruff check --isolated --line-length 100 --select E,F,W,I,B,UP,SIM,RUF,ANN scripts
uvx ruff format --isolated --line-length 100 --check scripts
```
