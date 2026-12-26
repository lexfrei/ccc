#!/usr/bin/env python3
"""Runnable check for check.py. Run: python3 test_check.py"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Final, NamedTuple

HOOK: Final[Path] = Path(__file__).with_name("check.py")
WRAPPED: Final[str] = "one\ntwo"
BLOCK_HEADER: Final[str] = (
    "BLOCKED: markdown content contains a paragraph that spans more than one line.\n"
    "CLAUDE.md rule: ONE continuous line per paragraph. The renderer wraps to viewer width.\n"
    "Reflow each multi-line paragraph onto a single line, then retry.\n"
    "\n"
)


class Result(NamedTuple):
    code: int
    stdout: str
    stderr: str


PASSES: Final[Result] = Result(0, "", "")

SINGLE_LINE_MARKDOWN: Final[dict[str, str]] = {
    "empty": "",
    "one line": "one long line",
    "paragraphs": "one\n\ntwo\n   \nthree\n",
    "headings": "# Title\ntext\n###### Six\ntext",
    "unordered list": "intro\n- a\n* b\n  + c\nafter",
    "ordered list": "intro\n1. a\n  12. b\nafter",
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
    "after a list item": ("- a\none\ntwo\n- b", ["2-3: one | two"]),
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
            "header after a number that starts no item": (
                "a\n2. | b | c |\n--- | ---\n1)",
                ["3-4: --- | --- | 1)"],
            ),
            "header without cells": ("- |\n  --- |\n  a", ["2-3: --- | | a"]),
            "item instead of a delimiter": ("a | b\n- | -\n\n  c\n  d", ["4-5: c | d"]),
            "header of dashes": ("--- | ---\n--- | ---\n1 | 2", []),
            "no delimiter row": ("a | b\n1 | 2", ["1-2: a | b | 1 | 2"]),
            "header without pipes": ("a\n--- | ---", ["1-2: a | --- | ---"]),
        }
    )


def test_hunk_cut_from_inside_a_fence_is_judged_as_prose() -> None:
    result = call("Edit", {"file_path": "/r/a.md", "new_string": "cd /srv\nmake"})
    assert result == blocked("lines 1-2: cd /srv | make")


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
    for name, check in list(globals().items()):
        if name.startswith("test_"):
            check()
            print(f"ok {name}")
