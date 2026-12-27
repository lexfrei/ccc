#!/usr/bin/env python3
"""Runnable check for check.py. Run: python3 test_check.py"""

from __future__ import annotations

import json
import os
import random
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Final, NamedTuple

import check

HOOK: Final[Path] = Path(__file__).with_name("check.py")
WRAPPED: Final[str] = "one\ntwo"
BLOCK_HEADER: Final[str] = (
    "BLOCKED: markdown content contains a paragraph that spans more than one line.\n"
    "CLAUDE.md rule: ONE continuous line per paragraph. The renderer wraps to viewer width.\n"
    "Reflow each multi-line paragraph onto a single line, then retry.\n"
    "If the lines are meant to be a code block, fix the indentation of its fence instead.\n"
    "\n"
)


class Result(NamedTuple):
    code: int
    stdout: str
    stderr: str


PASSES: Final[Result] = Result(0, "", "")

# Lines that open, close or interrupt every kind of block the scanner knows.
BLOCK_LINES: Final[tuple[str, ...]] = (
    *("", "a", "b c  ", "d\\", "# H", "===", "---", "--", "***", "+++", "a | b", "| a | b |"),
    *("--- | ---", "| - | - |", "--- |", "[a]: /x", "[^1]: a", "![a](b)", "`a", "\ta"),
    *("- ", "- a", "1. ", "2. a", "1) a", "2)", "1234567890. a", "- - a", "- # a", "- a | b"),
    *("- ```", "- > a", "- [a]: /x", "- <div>", "- <pre>a</pre>", "- <!-- a", "- <?a?>", "- !!! a"),
    *(
        "```",
        "~~~ a",
        "````",
        "```a``` b",
        "<!-- a",
        "-->",
        "<!-- a -->",
        "<div>",
        "</div>",
        "<br>",
    ),
    *("<pre>", "</pre>", "<pre>a</pre>", "<style>", "</style> a", "<!A>", "<?a", "?>", "<![CDATA["),
    *("> a", ">", "> - a", "> ```", "> <div>", "> a | b", "> --- | ---", ">> a", "> !!! a"),
    *("{{ end }}", "{{< /a >}}", "{: .a}", ":::", "!!! a", "??? a", '=== "a"'),
)

SINGLE_LINE_MARKDOWN: Final[dict[str, str]] = {
    "empty": "",
    "one line": "one long line",
    "paragraphs": "one\n\ntwo\n   \nthree\n",
    "headings": "# Title\ntext\n###### Six\ntext",
    "unordered list": "intro\n- a\n* b\n  + c\n\nafter",
    "ordered list": "intro\n1. a\n  12. b\n\nafter",
    "blockquote": "> a\n> b\n  > c",
    "table": "| a | b |\n| --- | --- |\n  | 1 | 2 |",
    "setext headings": "Title\n===\ntext\n\nTitle\n-\ntext",
    "admonitions": "!!! note\n    text\n\n??? tip\n    text",
    "html block": "<div>\ntext\n</div>",
    "rules": "text\n***\ntext\n_ _ _\ntext\n- - -\ntext",
    "single-line comment": "text\n<!-- a -->\ntext",
    "multi-line comment": "text\n<!-- a\nb\nc -->\ntext",
    "backtick fence": "text\n```text\na\nb\n```\ntext",
    "tilde fence": "text\n~~~\na\nb\n~~~\ntext",
    "other marker inside a fence": "```\n~~~\na\nb\n```\ntext",
    "yaml front matter": "---\na: 1\nb: 2\n---\ntext",
    "toml front matter": "+++\na = 1\nb = 2\n+++\ntext",
    "yaml front matter ended by dots": "---\na: 1\nb: 2\n...\ntext",
    "badge column": "[![a](b)](c)\n[![d](e)](f)",
    "image column": "![a](b)\n  ![c](d)\n[![e](f)](g)",
}

WRAPPED_MARKDOWN: Final[dict[str, tuple[str, list[str]]]] = {
    "whole text": ("one\ntwo\n  three  ", ["1-3: one | two | three"]),
    "between blanks": ("a\n\none\ntwo\n\nb", ["3-4: one | two"]),
    "after a heading": ("# T\none\ntwo\n# T", ["2-3: one | two"]),
    "after a list item": ("- a\n\none\ntwo\n- b", ["3-4: one | two"]),
    "before a fence": ("one\ntwo\n```\na\n```", ["1-2: one | two"]),
    "after a fence": ("```\na\n```\none\ntwo", ["4-5: one | two"]),
    "before a comment": ("one\ntwo\n<!-- a -->", ["1-2: one | two"]),
    "after a comment": ("<!-- a\nb -->\none\ntwo", ["3-4: one | two"]),
    "after a single-line comment": ("<!-- a -->\none\ntwo", ["2-3: one | two"]),
    "after front matter": ("---\na: 1\n---\none\ntwo", ["4-5: one | two"]),
    "badge next to prose": ("![a](b)\ntext", ["1-2: ![a](b) | text"]),
    "two paragraphs": ("a\nb\n\nc\nd", ["1-2: a | b", "4-5: c | d"]),
}


def run(stdin: bytes, decode_errors: str = "strict") -> Result:
    # The handler applied to undecodable stdin otherwise depends on the locale and Python version.
    env = {**os.environ, "PYTHONIOENCODING": f"utf-8:{decode_errors}"}
    done = subprocess.run(
        [sys.executable, str(HOOK)], input=stdin, env=env, capture_output=True, check=False
    )
    return Result(done.returncode, done.stdout.decode(), done.stderr.decode())


def call(tool_name: object, tool_input: object) -> Result:
    return run(json.dumps({"tool_name": tool_name, "tool_input": tool_input}).encode())


def write(content: object, file_path: object = "/r/a.md") -> Result:
    return call("Write", {"file_path": file_path, "content": content})


def edit_file(text: str | bytes, tool_name: str, *hunks: dict[str, object]) -> Result:
    """Run the hook for an edit of a file with this text; its name in the output is /r/a.md."""
    with tempfile.TemporaryDirectory() as folder:
        target = Path(folder) / "a.md"
        target.write_bytes(text if isinstance(text, bytes) else text.encode())
        path = str(target)
        if tool_name == "Edit":
            result = call("Edit", {"file_path": path, **hunks[0]})
        else:
            result = call("MultiEdit", {"file_path": path, "edits": list(hunks)})
    return result._replace(stderr=result.stderr.replace(path, "/r/a.md"))


def edit(text: str | bytes, old: str, new: str) -> Result:
    return edit_file(text, "Edit", {"old_string": old, "new_string": new})


def blocked(*lines: str, file_path: str = "/r/a.md") -> Result:
    listing = "".join(f"  - {line}\n" for line in lines)
    return Result(
        2,
        "",
        f"{BLOCK_HEADER}File: {file_path}\n"
        f"Offending paragraphs (line ranges relative to the supplied content):\n{listing}",
    )


def assert_judged(cases: dict[str, tuple[str, list[str]]]) -> None:
    """Check each text against the paragraphs it should be blocked for, none meaning it passes."""
    wrong: dict[str, str] = {}
    for name, (content, paragraphs) in cases.items():
        result = write(content)
        expected = blocked(*(f"lines {item}" for item in paragraphs)) if paragraphs else PASSES
        if result != expected:
            wrong[name] = f"exit {result.code}: {result.stderr.partition('content):')[2].strip()}"
    assert not wrong, wrong


def assert_unreadable(result: Result, reason: str) -> None:
    assert (result.code, result.stdout) == (1, ""), result
    assert result.stderr.startswith("md-no-hardwrap: hook input not checked: "), result
    assert reason in result.stderr, result
    assert result.stderr.count("\n") == 1 and result.stderr.endswith("\n"), result


def test_hook_can_be_executed_directly() -> None:
    assert os.access(HOOK, os.X_OK)
    assert HOOK.read_text(encoding="utf-8").startswith("#!/usr/bin/env python3\n")


def test_markdown_without_wrapped_paragraphs_passes() -> None:
    for name, content in SINGLE_LINE_MARKDOWN.items():
        assert write(content) == PASSES, name


def test_wrapped_paragraph_is_blocked_with_its_lines() -> None:
    assert_judged(WRAPPED_MARKDOWN)


def test_opening_rule_is_not_front_matter_unless_it_closes() -> None:
    assert_judged(
        {
            "rule at the top": ("---\n\none\ntwo", ["3-4: one | two"]),
            "toml closer for yaml": ("---\none\ntwo\n+++", ["2-4: one | two | +++"]),
            "yaml closer for toml": ("+++\n\none\ntwo\n---", ["3-4: one | two"]),
            "rule at the top, no wrap": ("---\n\none\n\ntwo", []),
        }
    )


def test_comment_ends_on_the_line_that_closes_it() -> None:
    assert_judged(
        {
            "text after a comment": ("<!-- a --> b\n\none\ntwo", ["3-4: one | two"]),
            "text after a long comment": ("<!-- a\nb --> c\none\ntwo", ["3-4: one | two"]),
            "closing line is not joined": ("<!-- a --> b\none", []),
            "still open": ("<!-- a -- > b\none\ntwo\n-->", []),
        }
    )


def test_comment_does_not_open_inside_a_fence() -> None:
    assert_judged(
        {
            "never closed": ("```\n<!-- a\n```\none\ntwo", ["4-5: one | two"]),
            "fence inside a comment": ("<!--\n```\n-->\none\ntwo", ["4-5: one | two"]),
            "code after the opener": ("```\n<!-- a\nb\nc\n```", []),
        }
    )


def test_ordered_list_with_parentheses_passes() -> None:
    assert_judged(
        {
            "items": ("1) a\n2) b\n10) c", []),
            "first item under prose": ("intro\n1) a\n2) b", []),
            "number inside prose": ("see step\n2) for more", ["1-2: see step | 2) for more"]),
            "three columns deep": ("intro\n   1) a\n   2) b", []),
            "four columns deep": ("a\n    1) b", ["1-2: a | 1) b"]),
            "no space": ("1)a\n2)b", ["1-2: 1)a | 2)b"]),
        }
    )


def test_link_reference_definitions_pass() -> None:
    assert_judged(
        {
            "plain": ("[a]: http://example.com\n[b c]: /x#y\n  [d]: <e f>", []),
            "titles": ('[a]: /x "t \\" u"\n[b]: /x \'t\'\n[c]: /x (t)', []),
            "escaped bracket": ("[a\\]b]: /x\n[c]: /y", []),
            "text follows": ("[a]: /x\none\ntwo", ["2-3: one | two"]),
            "inside a paragraph": ("one\n[a]: /x", ["1-2: one | [a]: /x"]),
            "not a destination": ("[a]: b c\n[d]: e f", ["1-2: [a]: b c | [d]: e f"]),
            "text after the title": ('[a]: /x "t" u\nv', ['1-2: [a]: /x "t" u | v']),
            "blank label": ("[ ]: /x\n[ ]: /y", ["1-2: [ ]: /x | [ ]: /y"]),
            "parentheses": ("[a]: /x(y)\n[b]: /x\\(", []),
            "open parenthesis": ("[a]: (see\nb", ["1-2: [a]: (see | b"]),
            "stray parenthesis": ("[a]: /x)y(\nb", ["1-2: [a]: /x)y( | b"]),
            "control character": ("[a]: /\x01\nb", ["1-2: [a]: /\x01 | b"]),
            "footnotes": ("[^1]: one\ntwo", ["1-2: [^1]: one | two"]),
        }
    )


def test_table_without_leading_pipes_passes() -> None:
    assert_judged(
        {
            "rows": ("a | b\n--- | ---\n1 | 2\n3 | 4", []),
            "alignment": ("a | b | c\n:-- | :-: | --:\n1 | 2 | 3\n4 | 5 | 6", []),
            "trailing pipes": ("a | b |\n--- | --- |\n1 | 2 |\n3 | 4 |", []),
            "leading pipe in the header": ("| a | b |\n--- | ---\n1 | 2\n3 | 4", []),
            "leading pipe in the delimiter": ("a | b\n| --- | --- |\n1 | 2\n3 | 4", []),
            "escaped pipe": ("a \\| b | c\\|\n--- | ---\n1 | 2\n3 | 4", []),
            "under one line of text": ("text\na | b\n--- | ---\n1 | 2", []),
            "under a paragraph": ("x\ny\na | b\n--- | ---\n1 | 2", ["1-2: x | y"]),
            "text below": ("a | b\n--- | ---\n1 | 2\none\ntwo", ["4-5: one | two"]),
            "text after a blank": (
                "a | b\n--- | ---\n1 | 2\n\nc | d\ne | f",
                ["5-6: c | d | e | f"],
            ),
            "text after a heading": (
                "a | b\n--- | ---\n1 | 2\n# T\nc | d\ne | f",
                ["5-6: c | d | e | f"],
            ),
            "mixed rows": ("a | b\n--- | ---\n| 1 | 2 |\n3 | 4\n5 | 6", []),
            "cell counts differ": (
                "a | b\n--- | --- | ---\n1 | 2",
                ["1-3: a | b | --- | --- | --- | 1 | 2"],
            ),
            "delimiter three columns deep": ("a | b\n   --- | ---\n1 | 2", []),
            "delimiter four columns deep": (
                "a | b\n    --- | ---",
                ["1-2: a | b | --- | ---"],
            ),
            "header four columns deep": (
                "a\n    b | c\n--- | ---",
                ["1-3: a | b | c | --- | ---"],
            ),
            "header with a pipe after the marker": ("- | a | b |\n  --- | ---\n  1 | 2", []),
            "header after a number that starts no item": (
                "a\n2. | b | c |\n--- | ---\n1)",
                ["3-4: --- | --- | 1)"],
            ),
            "one column": ("- a\n  --- |\n  b", []),
            "header without cells": ("- |\n  --- |\n  a", ["2-3: --- | | a"]),
            "item instead of a delimiter": ("a | b\n- | -\n\n  c\n  d", ["4-5: c | d"]),
            "header of dashes": ("--- | ---\n--- | ---\n1 | 2", []),
            "no delimiter row": ("a | b\n1 | 2", ["1-2: a | b | 1 | 2"]),
            "header without pipes": ("a\n--- | ---", ["1-2: a | --- | ---"]),
        }
    )


def test_list_item_wrapped_onto_the_next_line_is_blocked() -> None:
    assert_judged(
        {
            "bullet": ("- a\n  b\n- c", ["1-2: - a | b"]),
            "number": ("1. a\n   b", ["1-2: 1. a | b"]),
            "parenthesis": ("1) a\n   b\n2) c", ["1-2: 1) a | b"]),
            "next line not indented": ("- a\nb", ["1-2: - a | b"]),
            "next line indented deeper": ("- a\n        b", ["1-2: - a | b"]),
            "two continuation lines": ("- a\n  b\n  c", ["1-3: - a | b | c"]),
            "nested": ("- a\n  - b\n    c", ["2-3: - b | c"]),
            "nested on one line": ("- 1. a\n     b", ["1-2: - 1. a | b"]),
            "task": ("- [ ] a\n      b", ["1-2: - [ ] a | b"]),
            "tab after the marker": ("-\ta\n\tb", ["1-2: -\ta | b"]),
            "second paragraph": ("- a\n\n  b\n  c", ["3-4: b | c"]),
            "after a hard break": ("- a  \n  b\n  c", ["2-3: b | c"]),
            "number inside prose": ("- a\n  2) b", ["1-2: - a | 2) b"]),
            "text below a template tag": ("- a\n{{ b }}\nc", ["2-3: {{ b }} | c"]),
            "second paragraph below an attribute list": (
                "- a\n{: .b}\n\n    c\n    d",
                ["4-5: c | d"],
            ),
            "item below a template tag": ("- a\n{{ end }}\n-\n    b\n    c", ["4-5: b | c"]),
            "template tag inside a line": ("- a\n{{ b }} c", ["1-2: - a | {{ b }} c"]),
            "inline tag": ("- a\n<b>b</b> c", ["1-2: - a | <b>b</b> c"]),
            "heading four columns deep": ("- a\n      # b", ["1-2: - a | # b"]),
            "nested parenthesis four columns deep": ("1) a\n       1) b", ["1-2: 1) a | 1) b"]),
            "after a hard break, deep": ("- a  \n        b\n        c", ["2-3: b | c"]),
            "definition after a hard break": ("- a  \n  [b]: /x\n  c", ["2-3: [b]: /x | c"]),
            "escaped backslash": ("- a\\\\\n  b", ["1-2: - a\\\\ | b"]),
            "rows outside the item": (
                "- a | b\n  --- | ---\n1 | 2\n3 | 4",
                ["3-4: 1 | 2 | 3 | 4"],
            ),
            "delimiter outside the item": (
                "- a\n  | b | c |\n--- | ---\n1 | 2",
                ["3-4: --- | --- | 1 | 2"],
            ),
            "marker alone inside prose": ("a\n1.", ["1-2: a | 1."]),
            "text under a marker": ("-\n    a\n    b", ["2-3: a | b"]),
            "text under a marker and a space": ("- \n    a\n    b", ["2-3: a | b"]),
            "marker, blank line, text": ("-\n\n  a\n  b", ["3-4: a | b"]),
            "table row outside the item": (
                "- a\nb | c\n--- | ---",
                ["1-3: - a | b | c | --- | ---"],
            ),
        }
    )


def test_list_item_without_a_wrap_passes() -> None:
    assert_judged(
        {
            "several paragraphs": ("- a\n\n  b\n\n  c\n- d", []),
            "empty item": ("- \n- \n  a", []),
            "empty numbered item": ("1. a\n2.\n3. b", []),
            "empty bullet": ("* a\n*\n* b\n\n- a\n-\n- b", []),
            "underline, not an empty item": ("a\n-\nb", []),
            "hard break by spaces": ("- a  \n  b", []),
            "hard break by a backslash": ("- a\\\n  b", []),
            "hard break by a tag": ("- a<br>\n  b\n- c<BR /> \n  d", []),
            "heading": ("- # a\n  b", []),
            "template tag": ("{{ range .Items }}\n- {{ .Name }}\n{{ end }}", []),
            "shortcode": ("- a\n- b\n{{% /note %}}", []),
            "closing shortcode": ("- a\n{{< /note >}}</details> | |", []),
            "liquid tag": ("- a\n{% endif %}", []),
            "attribute list": ("- a\n{: .b}", []),
            "container": (":::note\n- a\n- b\n:::", []),
            "footnote": ("- a [^1]\n[^1]: b", []),
            "details": ("- a\n  <details><summary>b</summary>\n\n  c\n\n  </details>", []),
            "paragraph tag": ('- a\n<P align="center">b</P>', []),
            "empty heading": ("- a\n#", []),
            "content tab": ('- a\n=== "b"\n\n    c\n', []),
            "content tab under text": (
                'a\n=== "b"\n\n    c\n    d',
                ['1-2: a | === "b"', "4-5: c | d"],
            ),
            "item below text under a table": (
                "a | b\n--- | ---\nc\n2. d\n\n    e\n    f",
                ["6-7: e | f"],
            ),
            "heading of two lines": ("- a\n  b\n  ===", []),
            "table header outside the item": ("- a\nb | c\n  | --- | --- |\n  | 1 | 2 |", []),
            "items in an HTML block": ("<div>\n- a\nb\n- c\nd\n</div>", []),
            "heading three columns deep": ("- a\n     # b\n  c", []),
            "nested parenthesis": ("1) a\n   1) b\n   2) c\n2) d", []),
            "hard break by a tag with an attribute": ('- a<br clear="all">\n  b', []),
            "heading under the text": ("- a\n  # b\n  c", []),
            "quote": ("- > a\n  > b", []),
            "rule": ("- ***\n  a", []),
            "badges": ("- ![a](b)\n  ![c](d)", []),
            "table": ("- a | b\n  --- | ---\n  1 | 2\n  3 | 4", []),
            "table in an item with a pipe": ("- | a |\n  | - |\n  | b |", []),
            "definitions": ("- [a]: /x\n  [b]: /y", []),
            "fence on the marker line": ("- ```\n  a\n  b\n  ```\n- c", []),
            "fence below the text": ("- a\n  ```\n  b\n  c\n  ```\n- d", []),
            "fence below the list": ("- a\n\n```\nb\nc\n```", []),
            "comment below the list": ("- a\n\n<!--\nb\nc\n-->", []),
            "comment on the marker line": ("- <!-- a\n  b\n  c -->\n- d", []),
        }
    )


def test_long_line_is_judged_in_time() -> None:
    lines = {"markers": "- " * 20_000 + "x", "spaces in a tag": "<a" + " " * 50_000 + "x>y"}
    for name, line in lines.items():
        event = {
            "tool_name": "Write",
            "tool_input": {"file_path": "/r/a.md", "content": f"{line}\n\n{WRAPPED}"},
        }
        done = subprocess.run(
            [sys.executable, str(HOOK)],
            input=json.dumps(event).encode(),
            capture_output=True,
            timeout=5,
            check=False,
        )
        assert done.returncode == 2, (name, done)


def test_heading_counts_up_to_three_columns_deep() -> None:
    assert_judged(
        {
            "three columns": ("a\n   # b\nc", []),
            "four columns": ("a\n    # b", ["1-2: a | # b"]),
        }
    )


def test_text_that_goes_on_below_a_quote_is_judged() -> None:
    assert_judged(
        {
            "definition": ("> a\n[b]: /x\nc", ["2-3: [b]: /x | c"]),
            "table": ("> a\nb | c\n--- | ---", ["2-3: b | c | --- | ---"]),
            "number below a quote": ("> a\n2) b\n3) c", []),
            "item without text below a quote": ("> a\n-\n    b\n    c", ["3-4: b | c"]),
            "number below a definition": ("[a]: /x\n2) b\nc", ["2-3: 2) b | c"]),
            "consecutive definitions": ("[a]: /x\n[b]: /y\n[c]: /z", []),
            "definition after a blank": ("> a\n\n[b]: /x\nc", []),
            "definition below a stray pipe": ("| a\n[b]: /x\nc", ["2-3: [b]: /x | c"]),
        }
    )


def test_line_that_only_looks_like_a_block_does_not_end_the_text() -> None:
    assert_judged(
        {
            "item not numbered 1": ("a\n2. b\n3) c\nd", ["3-4: 3) c | d"]),
            "bullet four columns deep": ("a\n    - b\nc\n*", ["3-4: c | *"]),
            "quote four columns deep": ("a\n    > b\n2) c\nd", ["3-4: 2) c | d"]),
            "comment four columns deep": ("a\n    <!-- b\nc\nd", ["3-4: c | d"]),
            "tag in the text": ("a\n<br>\n2) b\nc", ["3-4: 2) b | c"]),
            "underline without a heading": ("--\n2) a\n3) b", ["2-3: 2) a | 3) b"]),
            "dash below a definition": ("[a]: /x\n-\n    b\n    c", ["3-4: b | c"]),
            "marker and fence in an HTML block": (
                "<div>\n- ```\n</div>\n\na\nb\n\n```sh\nc\n```",
                ["5-6: a | b"],
            ),
            "script with a blank line": (
                "<script>\n\n- a\n  b\n</script>\n- c\n  d",
                ["6-7: - c | d"],
            ),
            "exempt line after an HTML block that ends in the item": (
                "- <pre>a</pre>\n{{ end }}\n\nb\nc",
                ["4-5: b | c"],
            ),
            "loop over an HTML block": (
                "{{- range .a }}\n- <pre>{{ .b }}</pre>\n{{- end }}",
                [],
            ),
            "style on one line": ("<style>a</style>\n- b\n  c", ["2-3: - b | c"]),
            "fence not closed in time": ("<pre>\n```\n</pre>\n- a\n  b\n```", ["4-5: - a | b"]),
            "closing run too short": ("<div>\n````\na\n```\n\nb\nc", ["6-7: b | c"]),
            "fences without an end": (
                "- <div>\n  ```a\n- <div>\n  ```a\n\nb\nc",
                ["6-7: b | c"],
            ),
            "text left of the item with a table": (
                "- a | b\n  --- | ---\n  c\nd\n2) e",
                ["4-5: d | 2) e"],
            ),
            "code below text under a table": (
                "a | b\n--- | ---\nc\n    - d\n<br>\n- e\n  f",
                [],
            ),
            "admonition four columns deep": ("a\n    !!! b\nc\nd", ["3-4: c | d"]),
            "underline in a table": (
                "- a | b\n  --- | ---\n  ===\nc\n2) d",
                ["4-5: c | 2) d"],
            ),
            "dashes below a definition": ("[a]: /x\n---\n2) b\nc", ["3-4: 2) b | c"]),
            "delimiter row without a header": (
                "a\n--- | ---\nb | c\n--- | ---",
                ["1-4: a | --- | --- | b | c | --- | ---"],
            ),
            "text below HTML that ends a table": (
                "- a | b\n  --- | ---\n  <div>\nc\n    d",
                ["4-5: c | d"],
            ),
            "delimiter row below deep text": (
                "a\n     b\n--- | ---\n--- | ---",
                ["1-4: a | b | --- | --- | --- | ---"],
            ),
            "declaration": ("<!DOCTYPE html>\n- a\n  b", ["2-3: - a | b"]),
            "instruction with a blank line": (
                "<?a\n\n- b\n  c\n?>\n- d\n  e",
                ["4-5: c | ?>", "6-7: - d | e"],
            ),
            "CDATA with a blank line": (
                "<![CDATA[\n\n- a\n  b\n]]>\n- c\n  d",
                ["4-5: b | ]]>", "6-7: - c | d"],
            ),
            "admonition in an HTML block": ("<div>\n!!! a\n- b\nc", []),
            "tab title in an HTML block": ('<div>\n=== "a"\n- b\nc', []),
            "comment and a blank line in HTML": (
                "<div>\n<!-- a\n\nb -->\n- c\n  d",
                ["5-6: - c | d"],
            ),
            "tag left of the item": ("- a\n<br>\n- b\nc", []),
            "tag after more text of a definition": ("- [a]: /x\n    > b\n<br>\n- c\nd", []),
            "underline below a tab title": (
                '- a\nb\n=== "c"\n    ---',
                ['1-3: - a | b | === "c"'],
            ),
            "row left of the item": ("- a\n | b | c |\n  --- | ---\nd", ["3-4: --- | --- | d"]),
            "definition in an HTML block": (
                "- <br>\n  [a]: /x\n12) b\n\n    c\n    d",
                ["5-6: c | d"],
            ),
            "destination on a line of its own": (
                "[a]:\nb\n--\n    c\nd",
                ["1-2: [a]: | b", "4-5: c | d"],
            ),
            "number of ten digits": ("1234567890. a\n2) b\nc", ["2-3: 2) b | c"]),
            "marker and comment in an HTML block": (
                "<div>\n- <!-- a\n</div>\n\nb\nc",
                ["5-6: b | c"],
            ),
            "tag in a table": ("| a | b |\n| - | - |\n<br>\n1) c\nd", ["4-5: 1) c | d"]),
            "below an item with an HTML block": ("- <div>\n1) b\nc", ["2-3: 1) b | c"]),
            "definition below an item with an HTML block": (
                "- a\n\n  <p>b</p>\n[c]: /x\nd",
                ["3-4: <p>b</p> | [c]: /x"],
            ),
            "underline below an HTML block": (
                "- a\nb\n<p>c</p>\n---",
                ["1-3: - a | b | <p>c</p>"],
            ),
        }
    )


def test_quote_without_open_text_does_not_go_on_below() -> None:
    assert_judged(
        {
            "text": ("> a\nb\n2) c", []),
            "text four columns deep": ("> a\n>      b\nc\n2) d", []),
            "text after HTML": ("> <div>\n>\n> a\nb\n2) c", []),
            "code": (">     a\nb\n2) c", ["2-3: b | 2) c"]),
            "code in an item": ("> -     a\nb\n2) c", ["2-3: b | 2) c"]),
            "item without text": ("> -\nb\n2) c", ["2-3: b | 2) c"]),
            "fence": ("> ```\n> a\nb\n2) c", ["3-4: b | 2) c"]),
            "closed fence": ("> ```\n> a\n> ```\nb\n2) c", ["4-5: b | 2) c"]),
            "comment": ("> <!-- a\n> b -->\nc\n2) d", ["3-4: c | 2) d"]),
            "one-line comment": ("> <!-- a -->\nb\n2) c", ["2-3: b | 2) c"]),
            "HTML": ("> <div>\n> a\nb\n2) c", ["3-4: b | 2) c"]),
            "HTML in an inner quote": ("> > <div>\n> a\nb\n2) c", []),
            "item without text after an item": ("> 1. a\n> 2.\nb\n2) c", ["3-4: b | 2) c"]),
            "underline": ("> a\n> --\nb\n2) c", ["3-4: b | 2) c"]),
            "mark in the code": ("> ```\n>> a\n> b\nc\n2) d", ["4-5: c | 2) d"]),
            "numbers of ten digits between marks": (
                "> " + "1234567890. > " * 3000 + "a\n\nb\nc",
                ["3-4: b | c"],
            ),
            "marker without text in the text": ("> a\n> *\nb\n2) c", []),
            "table": ("> a | b\n> --- | ---\n> 1 | 2\nc\n2) d", ["4-5: c | 2) d"]),
            "header above a line outside the quote": (
                "> a | b\n    c\n> --- | ---\nd\n2) e",
                [],
            ),
            "text left of the item with a fence": ("> - ```\n> b\nc\n2) d", []),
            "definition": ("> [a]: /x\n> ===\nb\n2) c", []),
            "underline outside the inner quote": (">> a\n> ===\nb\n2) c", []),
            "item not numbered 1": ("> a\n> 2. ```\nb\n2) c", []),
            "second item": ("> 1. a\n> 2. ```\nb\n2) c", ["3-4: b | 2) c"]),
            "deeper quote": ("> a\n> >     b\nc\n2) d", ["3-4: c | 2) d"]),
            "heading in an inner quote": ("> - > # a\nb\n2) c", ["2-3: b | 2) c"]),
            "text in an inner quote": ("> - > a\nb\n2) c", []),
            "admonition": ("> !!! a\n>     ```\nb\n2) c", ["3-4: b | 2) c"]),
            "content tab": ('> === "a"\n>\n>     # b\nc\n2) d', ["4-5: c | 2) d"]),
            "outer item": ("> 1. - a\n>    # b\nc\n2) d", ["3-4: c | 2) d"]),
            "quote in the next item": ("- a\n  > <div>\n- > b\n  c\n  2) d", []),
            "style on one line": ("> <style>a</style>\nb\n2) c", ["2-3: b | 2) c"]),
            "blank line in an item": ("> - a\n>\n>   # b\nc\n2) d", ["4-5: c | 2) d"]),
        }
    )


def test_block_inside_a_list_item_ends_with_the_item() -> None:
    assert_judged(
        {
            "fence": ("- ```\n  a\n\nb\nc", ["4-5: b | c"]),
            "comment": ("- <!-- a\n\nb\nc", ["3-4: b | c"]),
            "after the fence": ("- ```\n  a\n  ```\n  b\n  c", ["4-5: b | c"]),
        }
    )


def test_admonition_text_is_judged() -> None:
    assert_judged(
        {
            "wrapped": ("!!! note\n    a\n    b", ["2-3: a | b"]),
            "second paragraph": ("!!! note\n    a\n\n    b\n    c", ["4-5: b | c"]),
            "in an item": ("- !!! note\n      a\n      b", ["2-3: a | b"]),
            "fence": ('??? tip "x"\n    ```\n    a\n    b\n    ```\n    c', []),
        }
    )


def test_indented_code_passes() -> None:
    assert_judged(
        {
            "after prose": ("a\n\n    b\n    c\n\n      d\n    e\n\nf", []),
            "at the top": ("    a\n    b", []),
            "by tabs": ("a\n\n\tb\n\tc", []),
            "after a heading": ("# T\n    a\n    b", []),
            "in an item": ("- a\n\n      b\n      c", []),
            "after a list and a heading": ("- a\n\n# T\n\n    b\n    c", []),
            "between items of different depth": ("10000. a\n\n    x\n\n       b\n       c", []),
            "in a numbered item": ("10. a\n\n        b\n        c", []),
            "on the marker line": ("-     a\n      b", []),
            "in an admonition": ("!!! note\n    a\n\n        b\n        c", []),
            "a fence shown as code": ("a\n\n    ```\n\nb\nc", ["5-6: b | c"]),
            "a list shown as code": ("a\n\n    - b\n      c", []),
            "under a setext heading": ("T\n===\n    a\n    b", []),
            "in an admonition in an item": (
                "- !!! note\n      a\n\n          b\n          c",
                [],
            ),
            "text of an admonition in an item": (
                "- !!! note\n      a\n\n        b\n        c",
                ["4-5: b | c"],
            ),
            "under a heading in a quote": ("> # a\n    - b\nc", []),
            "under an empty quote": (">\n    - b\nc", []),
            "directly under a quote": ("> a\n    b\n    c", ["2-3: b | c"]),
            "directly under a definition": ("[a]: /x\n    b\n    c", ["2-3: b | c"]),
            "directly under a stray pipe": ("| a\n    b\n    c", ["2-3: b | c"]),
            "directly under a stray =": ("===\n    a\n    b", ["2-3: a | b"]),
            "directly under prose": ("a\n    b", ["1-2: a | b"]),
            "three spaces": ("a\n\n   b\n   c", ["3-4: b | c"]),
            "text of an item": ("- a\n\n    b\n    c", ["3-4: b | c"]),
            "text of a numbered item": ("10. a\n\n    b\n    c", ["3-4: b | c"]),
            "text of a nested item": ("- a\n  - b\n\n    c\n    d", ["4-5: c | d"]),
            "text of a content tab": ('=== "T"\n\n    a\n    b', ["3-4: a | b"]),
            "in a content tab": ('=== "T"\n\n    a\n\n        b\n        c', []),
            "after an empty item and a blank": ("-\n\n    a\n    b", []),
            "text after code in an item": ("-\n      a\n\n    b\n    c", ["4-5: b | c"]),
            "prose after code": ("    a\nb\nc", ["2-3: b | c"]),
        }
    )


def test_indented_hunk_is_judged_unless_its_item_is_in_sight() -> None:
    hunk = {"file_path": "/r/a.md", "new_string": "    a\n    b"}
    assert call("Edit", hunk) == blocked("lines 1-2: a | b")
    hunk["new_string"] = "- a\n\n      b\n      c"
    assert call("Edit", hunk) == PASSES


def test_fence_is_closed_only_by_a_matching_run() -> None:
    assert_judged(
        {
            "closed, four columns deep under text": (
                "a\n    ```\nb\nc\n    ```",
                ["3-4: b | c"],
            ),
            "not closed, four columns deep under text": (
                "a\n    ```sh\nb\nc",
                ["3-4: b | c"],
            ),
            "closed, in an HTML block": ("<div>\n```\na\nb\n```\n</div>", []),
            "not closed, in an HTML block": ("<div>\n```\na\nb", ["3-4: a | b"]),
            "shorter run inside": ("````\n```\na\nb\n```\nc\nd\n````", []),
            "shorter tildes inside": ("~~~~\n~~~\na\nb\n~~~~", []),
            "run with a language inside": ("```\n```sh\na\nb\n```", []),
            "run indented as code inside": ("```\n    ```\na\nb\n```", []),
            "longer run": ("```\na\n`````\nb\nc", ["4-5: b | c"]),
            "spaces after the run": ("```\na\n```  \nb\nc", ["4-5: b | c"]),
            "indented run": ("```\na\n   ```\nb\nc", ["4-5: b | c"]),
            "run in an item": ("- ```\n  a\n     ```\n  b\n  c", ["4-5: b | c"]),
            "deep fence under prose": ("a\n    ```\n    b\n    ```\n\nc\nd", ["6-7: c | d"]),
            "deep fence in an item": (
                "- a\n      ```\n      b\n      ```\n\n  c\n  d",
                ["6-7: c | d"],
            ),
            "inline code at the start": ("```a``` b\nc", ["1-2: ```a``` b | c"]),
            "backtick after tildes": ("~~~ a`b\nc\nd\n~~~", []),
        }
    )


def test_deep_fence_in_a_hunk_on_its_own_is_closed() -> None:
    hunk = {"file_path": "/r/a.md", "new_string": "    ```\n    a\n    b\n    ```\n\nc\nd"}
    assert call("Edit", hunk) == blocked("lines 6-7: c | d")


def test_hunk_is_judged_in_its_place_in_the_file() -> None:
    passing: dict[str, tuple[str | bytes, str, str]] = {
        "fence": ("```\nx\n```", "x", "a\nb"),
        "long fence": ("````\n```\nx\n````", "x", "a\nb"),
        "fence in an item": ("- i\n  ```\n  x\n  ```", "  x", "  a\n  b"),
        "comment": ("<!--\nx\n-->", "x", "a\nb"),
        "front matter": ("---\nx: 1\n---", "x: 1", "a: 1\nb: 2"),
        "indented code": ("t\n\n    x\n", "    x", "    a\n    b"),
        "table": ("a | b\n--- | ---\nx | y", "x | y", "1 | 2\n3 | 4"),
        "table header": ("a | b\n--- | ---\n1 | 2", "a | b", "t\nc | d"),
        "rest of a heading line": ("# T x\n", "x", "y\nz"),
        "windows line ends": (b"```\r\nx\r\n```\r\n", "x", "a\nb"),
        "front matter after a byte order mark": ("\ufeff---\nx: 1\n---", "x: 1", "a: 1\nb: 2"),
    }
    for name, (text, old, new) in passing.items():
        result = edit(text, old, new)
        assert result == PASSES, (name, result)


def test_hunk_with_a_wrap_is_blocked_in_its_place() -> None:
    wrapped = {
        "prose": ("a\n\nx\n", "x", "one\ntwo", "1-2: one | two"),
        "below a fence": ("```\na\n```\nx", "x", "one\ntwo", "1-2: one | two"),
        "closes the fence": ("```\nx", "x", "a\n```\none\ntwo", "3-4: one | two"),
        "below a comment": ("<!-- a -->\nx", "x", "one\ntwo", "1-2: one | two"),
        "rule in mid-file": ("a\n\nx\n\n---\n", "x", "---\none\ntwo", "2-3: one | two"),
        "text of an item": ("- a\n\n    x", "    x", "    b\n    c", "1-2: b | c"),
        "end of an item": ("- a x\n", "x", "b\n  c", "1-2: - a b | c"),
        "under existing prose": ("a\nx\nb", "x", "c\nd", "1-2: c | d"),
    }
    for name, (text, old, new, paragraph) in wrapped.items():
        result = edit(text, old, new)
        assert result == blocked(f"lines {paragraph}"), (name, result)


def test_edit_below_an_html_block_that_ends_in_its_item_is_judged() -> None:
    text = "- <pre>a</pre>\n{{ end }}\n\nb\n"
    assert edit(text, "b", WRAPPED) == blocked("lines 1-2: one | two")
    assert edit(text, "b", "one") == PASSES


def test_wrap_already_in_the_file_is_not_blamed_on_the_edit() -> None:
    assert edit("one\ntwo\nx\n", "x", "three") == PASSES
    assert edit("one\ntwo\n\nx", "x", "three\n\nfour") == PASSES
    assert edit("one\n", "one", "one\ntwo") == blocked("lines 1-2: one | two")
    assert edit("one", "one", "one\n") == PASSES
    assert edit("a\nx\nb", "\nx\n", "\nc\n") == PASSES


def test_edits_of_one_call_are_placed_one_after_another() -> None:
    result = edit_file(
        "x\n\ny\n",
        "MultiEdit",
        {"old_string": "x", "new_string": "```\nz\n```"},
        {"old_string": "z", "new_string": "a\nb"},
        {"old_string": "y", "new_string": "one\ntwo"},
    )
    assert result == blocked("lines 1-2: one | two")
    result = edit_file(
        "p p\n\n```\nx\n```\n",
        "MultiEdit",
        {"old_string": "p", "new_string": "q", "replace_all": True},
        {"old_string": "x", "new_string": "a\nb"},
    )
    assert result == PASSES


def test_hunk_without_a_known_place_is_judged_on_its_own() -> None:
    expected = blocked("lines 1-2: cd /srv | make")
    new = "cd /srv\nmake"
    assert call("Edit", {"file_path": "/r/a.md", "old_string": "x", "new_string": new}) == expected
    assert edit("```\nx\nx\n```", "x", new) == expected
    assert edit("```\nx\n```", "y", new) == expected
    assert edit("```\nx\n```", "", new) == expected
    assert edit(b"```\nx\n\xff\n```", "x", new) == expected
    assert edit_file("```\nx\n```", "Edit", {"new_string": new}) == expected
    result = edit_file(
        "```\nx\n```",
        "MultiEdit",
        {"old_string": "y", "new_string": "z"},
        {"old_string": "x", "new_string": new},
    )
    assert result == expected


def test_fence_indented_too_far_under_a_line_of_text_is_blocked() -> None:
    def fenced(text: str, columns: int) -> str:
        return "\n".join([text, *(" " * columns + line for line in ("```", "a", "b", "```"))])

    assert_judged(
        {
            "at the text of the item": (fenced("- Run:", 2), []),
            "three columns past it": (fenced("- Run:", 5), []),
            "four columns past it": (fenced("- Run:", 6), ["3-4: a | b"]),
            "under a task": (fenced("- [ ] Run:", 6), ["3-4: a | b"]),
            "under a paragraph": (fenced("Run:", 4), ["3-4: a | b"]),
        }
    )


def test_every_text_is_judged_without_an_error() -> None:
    choice = random.Random(1)
    for _ in range(1500):
        lines = [
            " " * choice.choice((0, 0, 0, 1, 2, 3, 4, 6)) + choice.choice(BLOCK_LINES)
            for _ in range(choice.randint(2, 6))
        ]
        text = "\n".join(lines)
        for first in range(len(lines)):
            for last in range(first + 1, len(lines) + 1):
                fragment = "\n".join(lines[first:last])
                in_place = check.Body(text, range(first + 1, last + 1), first, is_fragment=False)
                for body in (in_place, check.whole(fragment, False), check.whole(fragment, True)):
                    try:
                        check.find_violations(body)
                    except Exception as error:
                        raise AssertionError(body) from error


def test_failure_of_the_check_is_reported_in_one_line() -> None:
    failing = (
        "import sys, check\n"
        "def fail(body): raise IndexError('list index out of range')\n"
        "check.find_violations = fail\n"
        "sys.exit(check.main())"
    )
    event = {"tool_name": "Write", "tool_input": {"file_path": "/r/a.md", "content": WRAPPED}}
    done = subprocess.run(
        [sys.executable, "-c", failing],
        input=json.dumps(event).encode(),
        cwd=HOOK.parent,
        capture_output=True,
        check=False,
    )
    message = b"md-no-hardwrap: this edit could not be checked: IndexError"
    assert (done.returncode, done.stdout, done.stderr.splitlines()) == (1, b"", [message]), done


def test_unusual_target_paths_do_not_break_the_hook() -> None:
    with tempfile.TemporaryDirectory(suffix=".md") as folder:
        pipe = f"{folder}/pipe.md"
        os.mkfifo(pipe)
        for path in (folder, pipe, "/r/\0.md", "/r/\ud800.md"):
            edit_input = {"file_path": path, "old_string": "x", "new_string": WRAPPED}
            assert call("Edit", edit_input).code == 2, path


def test_text_of_every_tool_is_checked() -> None:
    expected = blocked("lines 1-2: one | two")
    assert call("Write", {"file_path": "/r/a.md", "content": WRAPPED}) == expected
    assert call("Edit", {"file_path": "/r/a.md", "new_string": WRAPPED}) == expected
    hunks = [{"new_string": "fine"}, {"new_string": WRAPPED}, {"new_string": "a\nb"}]
    result = call("MultiEdit", {"file_path": "/r/a.md", "edits": hunks})
    assert result == blocked("lines 1-2: one | two", "lines 1-2: a | b")


def test_text_being_replaced_is_not_checked() -> None:
    edit = {"file_path": "/r/a.md", "old_string": WRAPPED, "new_string": "one two"}
    assert call("Edit", edit) == PASSES


def test_only_markdown_files_are_checked() -> None:
    for path in ("/r/a.md", "/r/A.MD", "/r/a.markdown", "/r/a.mdx", "/r/a.md.gotmpl"):
        expected = blocked("lines 1-2: one | two", file_path=path)
        assert write(WRAPPED, path) == expected, path
    for path in ("/r/a.txt", "/r/md", "/r/a.md.bak", ""):
        assert write(WRAPPED, path) == PASSES, path


def test_other_tools_are_ignored() -> None:
    for tool in ("Read", "NotebookEdit", "write", "", None, 7, ["Write"], {"Write": 1}):
        assert call(tool, {"file_path": "/r/a.md", "content": WRAPPED}) == PASSES, tool


def test_long_paragraph_is_truncated_in_the_message() -> None:
    fits = "a" * 80 + "\n" + "b" * 77
    assert write(fits) == blocked("lines 1-2: " + "a" * 80 + " | " + "b" * 77)
    assert write(fits + "b") == blocked("lines 1-2: " + "a" * 80 + " | " + "b" * 76 + "…")


def test_at_most_five_paragraphs_are_listed() -> None:
    listed = [f"lines {start}-{start + 1}: one | two" for start in (1, 4, 7, 10, 13)]
    assert write("\n\n".join([WRAPPED] * 5)) == blocked(*listed)
    assert write("\n\n".join([WRAPPED] * 7)) == blocked(*listed, "… and 2 more")


def test_a_single_paragraph_over_the_limit_is_counted() -> None:
    listed = [f"lines {start}-{start + 1}: one | two" for start in (1, 4, 7, 10, 13)]
    assert write("\n\n".join([WRAPPED] * 6)) == blocked(*listed, "… and 1 more")


def test_input_that_is_not_json_passes_silently() -> None:
    for stdin in (b"", b"not json", b'{"tool_name": "Write"', b"\xef\xbb\xbf{}"):
        assert run(stdin) == PASSES, stdin


def test_json_of_an_unexpected_shape_passes_silently() -> None:
    for stdin in (b"null", b"7", b"[]", b'"Write"', b"{}", b'{"tool_name": "Write"}'):
        assert run(stdin) == PASSES, stdin
    inputs: tuple[object, ...] = (None, 7, "text", [], {}, {"content": WRAPPED})
    for tool_input in inputs:
        assert call("Write", tool_input) == PASSES, tool_input
    for file_path in (None, 7, ["/r/a.md"]):
        assert write(WRAPPED, file_path) == PASSES, file_path
    for content in (None, 7, [WRAPPED]):
        assert write(content) == PASSES, content
        assert call("Edit", {"file_path": "/r/a.md", "new_string": content}) == PASSES, content
    malformed: tuple[object, ...] = (None, 7, WRAPPED, {"new_string": WRAPPED}, [WRAPPED, None, {}])
    for edits in malformed:
        assert call("MultiEdit", {"file_path": "/r/a.md", "edits": edits}) == PASSES, edits


def test_malformed_hunk_does_not_hide_the_others() -> None:
    hunks: list[object] = [None, {"new_string": 7}, {"new_string": WRAPPED}]
    result = call("MultiEdit", {"file_path": "/r/a.md", "edits": hunks})
    assert result == blocked("lines 1-2: one | two")


def test_block_does_not_depend_on_a_writable_stderr() -> None:
    for text in (WRAPPED, f"{WRAPPED} \ud800"):
        event = {"tool_name": "Write", "tool_input": {"file_path": "/r/a.md", "content": text}}
        for redirect in ("2>&-", "2</dev/null"):
            done = subprocess.run(
                ["/bin/sh", "-c", f'exec "$0" "$1" {redirect}', sys.executable, str(HOOK)],
                input=json.dumps(event).encode(),
                capture_output=True,
                check=False,
            )
            assert (done.returncode, done.stdout) == (2, b""), (text, redirect, done)


def test_undecodable_input_is_reported_when_decoding_is_strict() -> None:
    assert_unreadable(run(b"\xff\xfe"), "UnicodeDecodeError")


def test_undecodable_input_is_judged_when_bytes_are_escaped() -> None:
    assert run(b"\xff\xfe", "surrogateescape") == PASSES
    event = json.dumps(
        {"tool_name": "Write", "tool_input": {"file_path": "/r/a.md", "content": WRAPPED}}
    )
    result = run(event.encode().replace(b"two", b"two\xff"), "surrogateescape")
    assert result == blocked("lines 1-2: one | two\\udcff")


def test_input_nested_too_deep_is_reported() -> None:
    assert_unreadable(run(b"[" * 200_000), "RecursionError")


def test_closed_stdin_is_reported() -> None:
    done = subprocess.run(
        ["/bin/sh", "-c", 'exec "$0" "$1" <&-', sys.executable, str(HOOK)],
        capture_output=True,
        check=False,
    )
    result = Result(done.returncode, done.stdout.decode(), done.stderr.decode())
    assert_unreadable(result, "stdin is closed")


def test_unreadable_stdin_is_reported() -> None:
    with open(os.devnull, "wb") as write_only:
        done = subprocess.run(
            [sys.executable, str(HOOK)], stdin=write_only, capture_output=True, check=False
        )
    result = Result(done.returncode, done.stdout.decode(), done.stderr.decode())
    assert_unreadable(result, "OSError")


if __name__ == "__main__":
    for name, test in list(globals().items()):
        if name.startswith("test_"):
            test()
            print(f"ok {name}")
