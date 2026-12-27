# md-no-hardwrap

PreToolUse hook that blocks a `Write`, `Edit` or `MultiEdit` on a markdown file when the text it supplies contains a paragraph spanning more than one line. The rule is one continuous line per paragraph: the renderer wraps to the viewer's width, and hard wraps baked into the source break narrow viewports.

## What gets blocked

The hook looks at files ending in `.md`, `.markdown`, `.mdx` or `.md.gotmpl`, in any letter case. Two or more consecutive prose lines are a violation. The tool call is refused, and the model sees the line range and the text of up to five offending paragraphs, cut at 160 characters each, with a request to put each one on a single line and retry.

The text is split into blocks by the rules of [CommonMark](https://spec.commonmark.org/0.31.2/) and GitHub tables, with the exceptions listed under "Known limits". These are not prose and end a paragraph: blank lines, headings indented by up to three columns, setext underlines, blockquotes, tables, admonition openers (`!!!`, `???`), horizontal rules, lines that consist of an HTML tag, HTML comments, fenced and indented code. Consecutive link reference definitions pass too. Front matter at the top of a file is skipped if it is closed. A paragraph made only of badge or image rows passes, since a column of shields is the usual README layout.

A list item is a paragraph of its own, so an item that goes on to the next line is blocked, whether or not that line is indented. A `#` with nothing after it is an empty heading. A list marker without text directly under a line of prose is not an item but part of that prose, so a lone `2.` there is blocked. An item with several paragraphs passes as long as each one is a single line. So does an item whose first line ends in a hard break (two spaces, a backslash or `<br>`), and an item directly followed by a line that is not its text: a template tag such as `{{ end }}`, a `:::` container, an attribute list, the title of a content tab, a footnote definition or an HTML block. An image on the line below the item is part of its text, so that is blocked.

## Edits

An `Edit` or `MultiEdit` is judged in its place: the hook reads the target file, finds the old string and looks at what surrounds it. Code inserted into a fenced block passes, and the same lines inserted into prose are blocked. Only the lines the edit writes count, so a wrap that is already in the file does not block an unrelated edit.

If the file cannot be read, or the old string does not occur in it exactly once, the new text is judged on its own. Code from the middle of a fenced block is then read as prose. A `replace_all` edit with several matches is such a case.

## Known limits

Wrapped text that passes:

- a paragraph inside a blockquote
- a line that an edit adds right above or below prose already in the file, or splits off from it
- a line of prose that starts with `|`, consists of `=` signs, or starts like a bullet, a `2.` item or a fence, even where CommonMark would continue the paragraph
- text between two `---` lines when the first one opens the file, or a hunk judged on its own, since it looks like front matter
- text indented four columns outside a list, an admonition (`!!!`, `???`) or a MkDocs content tab (`=== "Title"`), since it looks like code
- a list item inside an HTML element that is wrapped onto one more line, unless a blank line follows the tag
- text in a fence or a comment directly under an HTML tag, although GitHub reads both as part of the HTML block
- badge or image rows that GitHub joins to a line above which only looks like a block, such as a bullet indented four columns under prose
- text directly under a link reference definition that looks like table delimiter rows (`--- | ---`)

Text that is blocked although its line breaks are intended:

- hard breaks outside the first line of a list item
- a line break inside a code span or an inline HTML comment. GitHub shows the break in a code span as a space, but the source is still wrapped, so a list item that breaks inside `` `git worktree list` `` is blocked on purpose
- a fenced block of several lines whose fence is indented too far: four or more columns past the text of the list item or paragraph directly above it, such as a fence six columns deep under `- Run:` or `- [ ] Run:`. GitHub sees no fence there and shows the commands as one inline code span. Indent the fence to the column right after the bullet or number, two in this example; joining the lines is not the fix
- lines under an opening `+++` that no second `+++` closes, even if a `---` follows
- consecutive footnote definitions
- lines inside an HTML element, or between a tag and the next blank line, that are not tags themselves
- a line without a `|` directly under a table, if another such line follows

Earlier versions stopped checking at an opening `---` that nothing closed, at a comment with text after its `-->`, and at a `<!--` or a line like ```` ```a``` b ```` that they took for the start of a block. The text below is judged now, and the limits above apply to it. Two lines joined by a hard break under such a `---`, for example, used to pass and are now blocked.

## Input it cannot read

Input that is not JSON, or is JSON of an unexpected shape, passes silently. When stdin is closed or not open for reading, or the JSON is nested too deeply to parse, the hook exits 1 with one line on stderr that names the problem. Claude Code treats that as a non-blocking error, so the tool call goes on through the normal flow.

If the check itself fails on a text, the hook also exits 1, with one line on stderr that names the type of the error. That edit goes through unchecked.

A directory as stdin is out of the hook's reach: Python itself stops with a fatal error before the script starts.

What happens to bytes that are not valid UTF-8 depends on the Python that runs the hook. Python 3.9 in a UTF-8 locale rejects them, with the same exit 1 and stderr line. Python 3.15, and Python 3.9 in the C locale, escape them, and the input is then judged like any other: a wrapped paragraph is still blocked.

A block exits 2 even when stderr is closed or cannot be written to; the model then gets no explanation.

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
