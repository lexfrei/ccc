#!/usr/bin/env python3
"""PreToolUse hook: refuse Write/Edit/MultiEdit on .md files when prose paragraphs span >1 line.

Reads the Claude Code hook protocol JSON from stdin:

    {
      "tool_name": "Write" | "Edit" | "MultiEdit",
      "tool_input": {
        "file_path": "/abs/path/to/file.md",
        "content"  : "..."                          # Write
        "new_string": "..."                         # Edit
        "edits": [{"new_string": "..."}, ...]       # MultiEdit
        ...
      },
      ...
    }

Exit codes per the Claude Code hook contract:

    0  -> allow tool call to proceed
    1  -> hook input could not be read; stderr names the problem, nothing is blocked
    2  -> block tool call; stderr is shown to the model

Bytes that are not valid UTF-8 end in exit 1 only where Python decodes stdin
strictly, as 3.9 does in a UTF-8 locale. Python 3.15, and 3.9 in the C locale,
escape such bytes, and the text is then judged like any other.

We only care about Write/Edit/MultiEdit targeting markdown files. For Edit /
MultiEdit the body we check is the `new_string` (per-hunk) -- a single hunk on
its own. A hunk that ends mid-sentence is fine if the surrounding file makes
the paragraph whole; we detect a violation only when the hunk itself contains
a >1-line paragraph (so the EDIT introduces the wrap). That keeps the
false-positive rate low on small in-place edits while still catching the
dominant failure mode -- a Claude reflex hardwrapping a fresh paragraph at
~72-80 chars.

Lines that are NOT prose-paragraph and therefore don't count toward the
"paragraph span" tally:

    * blank lines (separators)
    * fenced code blocks (```...``` or ~~~...~~~)
    * indented code blocks (>=4 spaces at start when not inside a list/admonition)
    * headings (^#+ )
    * list items (^[-*+], ^\\d+\\. or ^\\d+\\) -- one bullet per line is fine)
    * tables (lines starting with `|`, or any rows under a header and a delimiter row)
    * blockquotes (^> )
    * admonition openers (^!!! or ^??? -- MkDocs Material syntax)
    * horizontal rules (---, ***, ___ on a line)
    * HTML block tags
    * link reference definitions ([label]: destination "title"), unless inside a paragraph
    * YAML/TOML front-matter (--- ... --- or +++ ... +++ at the top), if it closes

Everything else is treated as prose: consecutive prose lines form one paragraph,
and any paragraph longer than ONE LINE is a violation. The renderer collapses
soft breaks to spaces anyway -- the hardwrap is purely a readability hazard on
narrow viewports and a friction source for diff review.

Special-case exemption: a paragraph whose every line is a badge (`[![...]...`)
or bare image (`![...]...`) row passes through unflagged. The canonical
GitHub README shields stack puts one shield per line as a column; collapsing
them would be wrong. A MIXED paragraph (some badges, some prose) is still a
violation -- that's almost always a wrapped-prose bug.
"""

from __future__ import annotations

import json
import re
import sys
from typing import Final, NamedTuple


class ToolCall(NamedTuple):
    file_path: str
    bodies: list[str]


class Violation(NamedTuple):
    start_line: int  # 1-based, first line of the offending paragraph
    end_line: int  # 1-based, last line of the offending paragraph
    text: str  # paragraph contents joined with " | " for the error msg


# Compiled regexes for line classification. All anchored at the start of the
# (left-stripped) line because indentation is handled separately for code-block
# detection.
_RE_HEADING: Final[re.Pattern[str]] = re.compile(r"^#{1,6}\s")
_RE_UNORDERED_LIST: Final[re.Pattern[str]] = re.compile(r"^\s*[-*+]\s")
_RE_ORDERED_LIST: Final[re.Pattern[str]] = re.compile(r"^\s*\d+\.\s")
_RE_ORDERED_PAREN: Final[re.Pattern[str]] = re.compile(r"^ {0,3}([0-9]{1,9})\)[ \t\r]")
_RE_BLOCKQUOTE: Final[re.Pattern[str]] = re.compile(r"^\s*>")
_RE_TABLE_ROW: Final[re.Pattern[str]] = re.compile(r"^\s*\|")
_RE_CELL_SEPARATOR: Final[re.Pattern[str]] = re.compile(r"(?<!\\)\|")
_RE_DELIMITER_CELL: Final[re.Pattern[str]] = re.compile(r"^:?-+:?$")
# Setext underlines: ===== or ----- (treat as non-paragraph so the preceding
# title line still gets paired with its underline without triggering)
_RE_SETEXT_UNDERLINE: Final[re.Pattern[str]] = re.compile(r"^\s*(=+|-+)\s*$")
_RE_ADMONITION_OPENER: Final[re.Pattern[str]] = re.compile(r"^\s*(\?\?\?|!!!)")
_RE_HTML_BLOCK: Final[re.Pattern[str]] = re.compile(r"^\s*</?[a-zA-Z][^>]*>?\s*$")
_RE_HTML_COMMENT_OPEN: Final[re.Pattern[str]] = re.compile(r"^\s*<!--")
_RE_FENCE: Final[re.Pattern[str]] = re.compile(r"^\s*(```|~~~)")
_RE_HR: Final[re.Pattern[str]] = re.compile(r"^\s*([-*_])(\s*\1){2,}\s*$")
_RE_FRONT_MATTER: Final[re.Pattern[str]] = re.compile(r"^\s*(---|\+\+\+)\s*$")
# Badge / image-link rows: canonical GitHub README layout puts one shield or
# image per line as a column. The lines collectively look like a "paragraph"
# (no blank lines between, no list-marker prefix), so they would otherwise
# trip the multi-line-paragraph rule. A paragraph composed ENTIRELY of these
# rows is exempted -- a single per-line shield is the conventional shape and
# collapsing them onto one line would be wrong. A MIXED paragraph (some
# badges, some prose) still triggers, because that's almost certainly a
# wrapped-prose bug rather than an intentional layout.
_RE_BADGE_ROW: Final[re.Pattern[str]] = re.compile(r"^\s*\[!\[")  # [![alt](img)](href)
_RE_IMAGE_ROW: Final[re.Pattern[str]] = re.compile(r"^\s*!\[")  # ![alt](img), no link around
_RE_ESCAPED: Final[re.Pattern[str]] = re.compile(r"\\.")
# `[label]: destination "title"`, nothing after it. GitHub reads `[^label]:` as a
# footnote, whose text is prose.
_RE_LINK_DEFINITION: Final[re.Pattern[str]] = re.compile(
    r"^[ \t]*\[(?!\^)(?!\s*\])(?:[^\[\]\\]|\\.)+\]:[ \t]*"
    r"(?:<[^<>]*>|(?P<bare>[^\s<\x00-\x1f\x7f][^\s\x00-\x1f\x7f]*))"
    r"(?:[ \t]+(?:\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|\((?:[^()\\]|\\.)*\)))?[ \t\r]*$"
)
# Admonition CONTENT is indented under the opener. We treat 4-space-indented
# continuation lines as still inside the admonition -- they ARE prose and
# multi-line indented prose is still a hardwrap. So indent does NOT escape the
# check; we just need to recognise the opener so we don't pair an admonition
# title with the next prose line.


def is_blank(line: str) -> bool:
    return line.strip() == ""


def is_badge_or_image_row(line: str) -> bool:
    """Return True iff line is a badge (`[![…`) or bare image (`![…`) row.

    Used by the close-paragraph step to exempt a paragraph whose every line
    is one of these shapes -- canonical README badge stacks.
    """
    return bool(_RE_BADGE_ROW.match(line) or _RE_IMAGE_ROW.match(line))


def classify_non_paragraph(line: str) -> bool:
    """Return True iff this line is something that breaks paragraph continuity."""
    if _RE_HEADING.match(line):
        return True
    if _RE_UNORDERED_LIST.match(line):
        return True
    if _RE_ORDERED_LIST.match(line):
        return True
    if _RE_BLOCKQUOTE.match(line):
        return True
    if _RE_TABLE_ROW.match(line):
        return True
    if _RE_SETEXT_UNDERLINE.match(line):
        return True
    if _RE_ADMONITION_OPENER.match(line):
        return True
    if _RE_HTML_BLOCK.match(line):
        return True
    return bool(_RE_HR.match(line))


def is_link_definition(line: str) -> bool:
    match = _RE_LINK_DEFINITION.match(line)
    if match is None:
        return False
    # A destination without angle brackets needs balanced parentheses.
    depth = 0
    for char in _RE_ESCAPED.sub("", match["bare"] or ""):
        depth += {"(": 1, ")": -1}.get(char, 0)
        if depth < 0:
            return False
    return depth == 0


def table_cells(row: str) -> list[str]:
    row = row.strip(" \t\r").removeprefix("|")
    if row.endswith("|") and not row.endswith("\\|"):
        row = row[:-1]
    return [cell.strip(" \t") for cell in _RE_CELL_SEPARATOR.split(row)]


def is_delimiter_row(line: str) -> bool:
    if "|" not in line:
        return False
    return all(_RE_DELIMITER_CELL.match(cell) for cell in table_cells(line))


def opens_table(header: str, delimiter: str) -> bool:
    """Return True iff the two lines are a table header and its delimiter row."""
    if any(row.startswith(("    ", "\t")) for row in (header, delimiter)):
        return False
    if not is_delimiter_row(delimiter) or header.strip() == "|":
        return False
    return len(table_cells(header)) == len(table_cells(delimiter))


def front_matter_length(lines: list[str]) -> int:
    """Return how many leading lines are front matter: 0 unless a closing delimiter is found.

    An opening `---` that nothing closes is a horizontal rule. YAML may also
    end with `...`.
    """
    opener = _RE_FRONT_MATTER.match(lines[0])
    if opener is None:
        return 0
    closers = ("---", "...") if opener[1] == "---" else ("+++",)
    for count, line in enumerate(lines[1:], start=2):
        if line.strip() in closers:
            return count
    return 0


def find_violations(content: str) -> list[Violation]:
    """Scan content; return list of multi-line prose paragraphs (1-based line numbers)."""
    violations: list[Violation] = []

    lines = content.split("\n")

    in_fence = False
    fence_marker = ""  # "```" or "~~~"
    in_html_comment = False
    in_table = False

    para_start: int | None = None
    para_lines: list[str] = []

    def close_paragraph(end_line_inclusive: int) -> None:
        nonlocal para_start, para_lines, in_table
        # Exempt paragraphs whose every line is a badge / image row -- the
        # canonical README shields stack is one-per-line by convention,
        # not a hardwrap. A mixed paragraph (some badges, some prose) is
        # still a violation; that's almost always wrapped prose.
        if (
            para_start is not None
            and len(para_lines) > 1
            and not all(is_badge_or_image_row(line) for line in para_lines)
        ):
            violations.append(
                Violation(
                    start_line=para_start,
                    end_line=end_line_inclusive,
                    text=" | ".join(s.strip() for s in para_lines),
                )
            )
        para_start = None
        para_lines = []
        in_table = False

    body_start = front_matter_length(lines)
    for idx, raw in enumerate(lines[body_start:], start=body_start + 1):
        # HTML-comment block handling. A `<!--` opens; `-->` closes. While
        # inside, every line is non-paragraph (multi-line HTML comments are
        # routine in docs corpora and obviously not prose).
        if in_html_comment:
            if "-->" in raw:
                in_html_comment = False
            continue

        # Fence handling next (fences are recognised regardless of indentation
        # to keep things simple; misses cases with weird nested indent but those
        # are rare in practice).
        fence_match = _RE_FENCE.match(raw)
        if fence_match:
            close_paragraph(idx - 1)
            if not in_fence:
                in_fence = True
                fence_marker = fence_match.group(1)
            else:
                # Only close on a matching marker
                if fence_marker in raw:
                    in_fence = False
                    fence_marker = ""
            continue

        if in_fence:
            # Inside code fence: everything is non-paragraph and untouched
            continue

        if _RE_HTML_COMMENT_OPEN.match(raw):
            close_paragraph(idx - 1)
            # Single-line `<!-- foo -->` closes immediately; multi-line opens.
            # The rest of the closing line belongs to the HTML block, so it
            # does not form a paragraph with the line below.
            if "-->" not in raw:
                in_html_comment = True
            continue

        if is_blank(raw):
            close_paragraph(idx - 1)
            continue

        # The header is the last line of the paragraph above, or a row that
        # starts with `|` and so never became part of one.
        header = lines[idx - 2] if idx > body_start + 1 else ""
        if (para_lines or _RE_TABLE_ROW.match(header)) and opens_table(header, raw):
            if para_lines:
                para_lines.pop()
            close_paragraph(idx - 2)
            in_table = True
            continue
        if in_table and _RE_TABLE_ROW.match(raw):
            continue

        if classify_non_paragraph(raw):
            close_paragraph(idx - 1)
            continue

        # `2) x` under a line of prose continues that prose: only an item
        # numbered 1 can interrupt a paragraph.
        paren = _RE_ORDERED_PAREN.match(raw)
        if paren and (para_start is None or int(paren[1]) == 1):
            close_paragraph(idx - 1)
            continue

        # A definition cannot interrupt a paragraph; there it is prose.
        if para_start is None and is_link_definition(raw):
            continue

        # GitHub takes any line up to a blank one for a row. Without a `|` it is
        # more likely prose that lacks the blank line, so judge it.
        if in_table and "|" in raw:
            continue
        in_table = False

        # Prose line
        if para_start is None:
            para_start = idx
        para_lines.append(raw)

    # Flush trailing paragraph
    close_paragraph(len(lines))

    return violations


def truncate(text: str, limit: int = 160) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def parse_event(event: object) -> ToolCall | None:
    """Return the target file and the text going into it.

    None means there is nothing to check: another tool, or a payload whose
    shape does not match the protocol.
    """
    if not isinstance(event, dict):
        return None

    tool_name: object = event.get("tool_name", "")
    if tool_name not in ("Write", "Edit", "MultiEdit"):
        return None

    tool_input: object = event.get("tool_input")
    if not isinstance(tool_input, dict):
        return None

    file_path: object = tool_input.get("file_path")
    if not isinstance(file_path, str):
        return None

    # Write supplies "content"; Edit supplies "new_string"; MultiEdit supplies
    # "edits" with per-hunk "new_string". All three are matched by the
    # PreToolUse matcher in hooks.json, so all three branches are live code.
    supplied: list[object] = [tool_input.get("content"), tool_input.get("new_string")]
    edits: object = tool_input.get("edits")
    if isinstance(edits, list):
        supplied.extend(edit.get("new_string") for edit in edits if isinstance(edit, dict))

    return ToolCall(file_path, [body for body in supplied if isinstance(body, str)])


def main() -> int:
    if sys.stdin is None:
        sys.exit("md-no-hardwrap: hook input not checked: stdin is closed")
    # json.load stays in this frame: one call deeper, Python 3.9 would refuse
    # input nested one level less than it does here.
    try:
        event: object = json.load(sys.stdin)
    except json.JSONDecodeError:
        # If we can't parse the hook payload, don't block -- let Claude proceed
        # and surface the issue elsewhere.
        return 0
    except (OSError, ValueError, RecursionError) as exc:
        sys.exit(f"md-no-hardwrap: hook input not checked: {type(exc).__name__}: {exc}")

    call = parse_event(event)
    if call is None:
        return 0

    if not call.file_path.lower().endswith((".md", ".markdown", ".mdx", ".md.gotmpl")):
        return 0

    all_violations: list[Violation] = []

    for body in call.bodies:
        all_violations.extend(find_violations(body))

    if not all_violations:
        return 0

    # Build the block message
    lines_out: list[str] = []
    lines_out.append(
        "BLOCKED: markdown content contains a paragraph that spans more than one line."
    )
    lines_out.append(
        "CLAUDE.md rule: ONE continuous line per paragraph. The renderer wraps to viewer width."
    )
    lines_out.append("Reflow each multi-line paragraph onto a single line, then retry.")
    lines_out.append("")
    lines_out.append(f"File: {call.file_path}")
    lines_out.append("Offending paragraphs (line ranges relative to the supplied content):")
    for v in all_violations[:5]:
        lines_out.append(f"  - lines {v.start_line}-{v.end_line}: {truncate(v.text)}")

    if len(all_violations) > 5:
        lines_out.append(f"  - … and {len(all_violations) - 5} more")

    print("\n".join(lines_out), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
