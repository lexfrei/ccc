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
    1  -> hook input could not be read, or the check itself failed; stderr names
          the problem, nothing is blocked
    2  -> block tool call; stderr is shown to the model. The code is the same if
          stderr is closed or cannot be written to

Bytes that are not valid UTF-8 end in exit 1 only where Python decodes stdin
strictly, as 3.9 does in a UTF-8 locale. Python 3.15, and 3.9 in the C locale,
escape such bytes, and the text is then judged like any other.

We only care about Write/Edit/MultiEdit targeting markdown files. For Edit /
MultiEdit the body we check is the `new_string` (per-hunk), read in its place in
the target file, so a hunk inside a code fence, a comment or front matter is not
taken for prose. If the file cannot be read, or `old_string` is not found exactly
once, the hunk is read on its own. A hunk that ends mid-sentence is fine if the
surrounding file makes the paragraph whole; we detect a violation only when the
hunk itself contains a >1-line paragraph (so the EDIT introduces the wrap). That
keeps the false-positive rate low on small in-place edits while still catching
the dominant failure mode -- a Claude reflex hardwrapping a fresh paragraph at
~72-80 chars.

Lines that are NOT prose-paragraph and therefore don't count toward the
"paragraph span" tally:

    * blank lines (separators)
    * fenced code blocks (```...``` or ~~~...~~~, closed by a run at least as long)
    * indented code blocks (>=4 spaces deeper than the list item, admonition or
      content tab they are in, and not directly under a line of prose). In a hunk
      read on its own, only under an item that the hunk itself contains
    * headings (^#+ , indented by up to three columns)
    * list items (^[-*+], ^\\d+\\. or ^\\d+\\)) end the paragraph above. The text of
      an item starts a new one, so an item wrapped onto the next line is a violation,
      unless its first line ends in a hard break (two spaces, a backslash or <br>)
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
import os
import re
import sys
from bisect import bisect
from itertools import groupby
from typing import Final, NamedTuple


class Replacement(NamedTuple):
    old: str
    new: str
    replace_all: bool


class ToolCall(NamedTuple):
    file_path: str
    content: str | None
    edits: list[Replacement]


class Body(NamedTuple):
    text: str
    supplied: range  # 1-based numbers of the lines the tool call writes
    lines_above: int  # how many lines of the text precede the supplied ones
    is_fragment: bool  # cut out of a file, and what surrounds it is unknown


class Quote(NamedTuple):
    level: int  # how many `>` the line has
    # What ends the code, HTML or table the line is in: a fence, `-->` or, for a blank
    # line, " " or, in a table, "|". Empty if it is in none.
    block: str
    columns: tuple[int, ...]  # content columns of the list items it is in
    defines: bool = False  # whether the open text is link definitions only
    text: str = ""  # the line without its marks if text goes on from it


class ProseLine(NamedTuple):
    number: int  # 1-based
    text: str
    is_badge: bool
    counts: bool  # False if it cannot be the start or the end of a wrap


class Violation(NamedTuple):
    start_line: int  # 1-based, first line of the offending paragraph
    end_line: int  # 1-based, last line of the offending paragraph
    text: str  # paragraph contents joined with " | " for the error msg


# Compiled regexes for line classification. All anchored at the start of the
# (left-stripped) line because indentation is handled separately for code-block
# detection.
_RE_HEADING: Final[re.Pattern[str]] = re.compile(r"^ {0,3}#{1,6}(?:\s|$)")
_RE_LIST_ITEM: Final[re.Pattern[str]] = re.compile(
    r"^\s*(?:[-*+]|(?P<number>\d+)\.|(?P<paren>[0-9]{1,9})\)(?=[ \t\r]|$))(?=\s|$)"
)
# Each level rescans the line, and a line of markers alone could outlast the hook
# timeout, which lets the call through.
_MAX_NESTING: Final[int] = 50
_RE_HARD_BREAK: Final[re.Pattern[str]] = re.compile(
    r"(?: {2}|(?<!\\)(?:\\\\)*\\|(?i:<br(?:\s[^<>]*)?/?>)\s*)\r?$"
)
_RE_BLOCKQUOTE: Final[re.Pattern[str]] = re.compile(r"^\s*>")
_RE_TABLE_ROW: Final[re.Pattern[str]] = re.compile(r"^\s*\|")
_RE_CELL_SEPARATOR: Final[re.Pattern[str]] = re.compile(r"(?<!\\)\|")
_RE_DELIMITER_CELL: Final[re.Pattern[str]] = re.compile(r"^:?-+:?$")
# Setext underlines: ===== or ----- (treat as non-paragraph so the preceding
# title line still gets paired with its underline without triggering)
_RE_SETEXT_UNDERLINE: Final[re.Pattern[str]] = re.compile(r"^\s*(=+|-+)\s*$")
_RE_ADMONITION_OPENER: Final[re.Pattern[str]] = re.compile(r"^\s*(\?\?\?|!!!)")
_RE_HTML_BLOCK: Final[re.Pattern[str]] = re.compile(r"^\s*</?[a-zA-Z][^>]*(?:>\s*)?$")
_RE_HTML_COMMENT_OPEN: Final[re.Pattern[str]] = re.compile(r"^\s*<!--")
# A backtick fence has no backtick after the opening run; "```a``` b" is prose.
_RE_FENCE_OPEN: Final[re.Pattern[str]] = re.compile(r"^\s*(`{3,}(?!.*`)|~{3,})")
_RE_FENCE_CLOSE: Final[re.Pattern[str]] = re.compile(r"^ *(`{3,}|~{3,})\s*$")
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
# Not CommonMark: template tags, attribute lists, `:::` containers and footnote
# definitions. Under a list item they are not the next line of its text.
_RE_ITEM_TEXT_EXEMPTIONS: Final[re.Pattern[str]] = re.compile(
    r"^\s*(?:\{.*\}\s*$|\{\{[<%]\s*/|:::|\[\^[^\]\s]+\]:)"
)
# HTML blocks that can interrupt a paragraph.
_RE_HTML_INTERRUPTS: Final[re.Pattern[str]] = re.compile(
    r"^\s*(?:<\?|<!(?:[a-z]|\[CDATA\[)|<(?:pre|script|style|textarea)(?:[\s>]|$)"
    r"|</?(?:address|article|aside|base|basefont|blockquote|body|caption|center|col"
    r"|colgroup|dd|details|dialog|dir|div|dl|dt|fieldset|figcaption|figure|footer|form"
    r"|frame|frameset|h[1-6]|head|header|hr|html|iframe|legend|li|link|main|menu"
    r"|menuitem|nav|noframes|ol|optgroup|option|p|param|search|section|summary|table"
    r"|tbody|td|tfoot|th|thead|title|tr|track|ul)(?:\s|/?>|$))",
    re.IGNORECASE,
)
# HTML blocks that go on over blank lines, each with what ends it.
_HTML_ENDS: Final[tuple[tuple[re.Pattern[str], re.Pattern[str]], ...]] = (
    (
        re.compile(r"^\s*<(?:pre|script|style|textarea)(?:[\s>]|$)", re.IGNORECASE),
        re.compile(r"</(?:pre|script|style|textarea)>", re.IGNORECASE),
    ),
    (re.compile(r"^\s*<\?"), re.compile(r"\?>")),
    (re.compile(r"^\s*<!\[CDATA\["), re.compile(r"\]\]>")),
    (re.compile(r"^\s*<![a-zA-Z]"), re.compile(r">")),
)
_RE_NESTED_MARKS: Final[re.Pattern[str]] = re.compile(
    r"^(?:\s*(?:>|(?:[-*+]|\d+\.|[0-9]{1,9}\))(?=\s|$)))+\s*"
)
_RE_INDENTED_ROW: Final[re.Pattern[str]] = re.compile(r"^\s+\|")
_RE_QUOTE_MARK: Final[re.Pattern[str]] = re.compile(r"^ {0,3}> ?")
# The title of a MkDocs content tab: `=== "Linux"`. Its body is indented like that
# of an admonition.
_RE_TAB_TITLE: Final[re.Pattern[str]] = re.compile(r"^\s*===[!+]? \"")


def is_blank(line: str) -> bool:
    return line.strip() == ""


def indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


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
    if _RE_BLOCKQUOTE.match(line):
        return True
    if _RE_TABLE_ROW.match(line):
        return True
    if _RE_SETEXT_UNDERLINE.match(line):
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
    # A dash and a space start a list item.
    if "|" not in line or _RE_LIST_ITEM.match(line):
        return False
    return all(_RE_DELIMITER_CELL.match(cell) for cell in table_cells(line))


def opens_table(header: str, delimiter: str) -> bool:
    """Return True iff the two lines are a table header and its delimiter row."""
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


def html_end_of(line: str) -> re.Pattern[str] | None:
    """Return what ends the HTML block the line starts, None for a blank line."""
    return next((end for start, end in _HTML_ENDS if start.match(line)), None)


def is_first(item: re.Match[str]) -> bool:
    return (item["number"] or item["paren"] or "1").lstrip("0") == "1"


def read_quote(line: str, is_open: bool, above: Quote | None) -> tuple[bool, Quote]:
    """Read a quote line after line.

    `above` is the line of the quote before it, if there is one; `is_open` tells whether
    text goes on from there. Return the same for this line.
    """
    level = 0
    code_level = above.level if above and above.block else len(line)
    while level < code_level and (mark := _RE_QUOTE_MARK.match(line)):
        line = line[mark.end() :]
        level += 1
    columns: tuple[int, ...] = ()
    block = ""
    if above and above.level == level:
        columns = above.columns
        if is_open or is_blank(line) or indent_of(line) >= (columns[-1] if columns else 0):
            block = above.block
    if block:
        if block in {" ", "|"}:
            ends = is_blank(line)
        elif block == "-->":
            ends = block in line
        else:
            closing = _RE_FENCE_CLOSE.match(line)
            ends = closing is not None and closing[1].startswith(block)
        return False, Quote(level, "" if ends else block, columns)
    if is_blank(line):
        return False, Quote(level, "", columns)
    # A deeper quote is a new block.
    is_open = is_open and above is not None and level <= above.level
    inside = tuple(column for column in columns if column <= indent_of(line))
    is_open_here = is_open and above is not None and above.level == level and inside == columns
    base = inside[-1] if inside else 0
    if indent_of(line) - base >= 4:
        return is_open, Quote(level, "", columns if is_open else inside)
    line = line[base:]
    if is_open_here and above and not above.defines and _RE_SETEXT_UNDERLINE.match(line):
        return False, Quote(level, "", columns)
    if is_open_here and above and opens_table(above.text, line):
        return False, Quote(level, "|", columns)
    while (
        len(inside) < _MAX_NESTING
        and not _RE_HR.match(line)
        and (item := _RE_LIST_ITEM.match(line))
    ):
        line = line[item.end() :]
        # Only an item numbered 1 with text can interrupt a paragraph.
        if is_open_here and (is_blank(line) or not is_first(item)):
            return True, Quote(level, "", columns)
        base += item.end() + 1
        is_open = is_open_here = False
        inside = columns = (*inside, base)
        if is_blank(line) or indent_of(line) > 4:
            return False, Quote(level, "", columns)
        line = line.strip()
    # A quote in the item: whether text goes on from it is all that is kept.
    if _RE_QUOTE_MARK.match(line.lstrip()):
        text = _RE_NESTED_MARKS.sub("", line)
        return read_quote(text, False, None)[0], Quote(level, "", inside)
    # Where the body of an admonition or a content tab begins.
    body_column = base + indent_of(line) + 4
    if _RE_ADMONITION_OPENER.match(line):
        return False, Quote(level, "", (*inside, body_column))
    if fence := _RE_FENCE_OPEN.match(line):
        block = fence[1]
    elif _RE_HTML_COMMENT_OPEN.match(line):
        block = "" if "-->" in line else "-->"
    elif _RE_HTML_INTERRUPTS.match(line) or (_RE_HTML_BLOCK.match(line) and not is_open):
        end = html_end_of(line)
        block = "" if end and end.search(line) else " "
    elif not (_RE_HEADING.match(line) or _RE_HR.match(line)):
        if not is_open:
            columns = (*inside, body_column) if _RE_TAB_TITLE.match(line) else inside
        defines = is_link_definition(line) and (not is_open or (above is None or above.defines))
        return True, Quote(level, "", columns, defines, line)
    return False, Quote(level, block, inside)


def find_violations(body: Body) -> list[Violation]:
    """Scan the text; return the multi-line prose paragraphs the call supplies.

    Line numbers are 1-based and relative to the supplied text.
    """
    violations: list[Violation] = []

    lines = body.text.split("\n")
    body_start = front_matter_length(lines)

    fence_marker = ""  # the opening run, e.g. "```"
    fence_limit = 0  # a closing run is indented less than this
    closing_runs = [
        (number, indent_of(run[0]), run[1])
        for number, line in enumerate(lines, start=1)
        if (run := _RE_FENCE_CLOSE.match(line.expandtabs(4)))
    ]
    unclosed: dict[tuple[str, int], int] = {}  # the limits no closing run was found for
    in_html_comment = False
    in_table = False
    is_tableless = False  # the open paragraph cannot turn into a table
    in_html_block = False  # its text is not split into items
    html_end: re.Pattern[str] | None = None  # what ends it, None for a blank line
    html_last = 0  # number of the line with that end
    html_ends: dict[re.Pattern[str], int] = {}  # the last value of it for each end
    html_line = -1  # number of the last line in an HTML block
    html_containers: list[int] = []  # those around the HTML block

    in_quote = False  # the open paragraph began in a quote above
    quote: Quote | None = None  # the last line with a `>`
    quote_line: tuple[int, list[int]] = (-1, [])  # its number and the items it is in
    follows_definition = False
    tab_line = -1  # number of the last title of a content tab
    table_text = -1  # number of the last line under a table that is judged as prose
    item_line = -1  # number of the last line that started an item with text
    marker_line = -1  # number of the last line with a list marker
    item_text = ""  # that line with its markers blanked out
    is_empty_item = False  # the last line read is a list marker without text

    # Content columns of the open list items, admonitions and content tabs, the
    # outermost first.
    containers: list[int] = []
    inside: list[int] = []  # those of them that the current line is indented to
    paragraph: list[ProseLine] = []

    def close_paragraph() -> None:
        nonlocal in_table, in_quote, follows_definition, is_tableless
        # Exempt paragraphs whose every line is a badge / image row -- the
        # canonical README shields stack is one-per-line by convention,
        # not a hardwrap. A mixed paragraph (some badges, some prose) is
        # still a violation; that's almost always wrapped prose.
        for counts, group in groupby(paragraph, key=lambda line: line.counts):
            written = [line for line in group if line.number in body.supplied]
            if counts and len(written) > 1 and not all(line.is_badge for line in written):
                violations.append(
                    Violation(
                        start_line=written[0].number - body.lines_above,
                        end_line=written[-1].number - body.lines_above,
                        text=" | ".join(line.text for line in written),
                    )
                )
        paragraph.clear()
        in_table = in_quote = follows_definition = is_tableless = False

    def is_closed(marker: str, number: int) -> bool:
        """Return True iff a closing run follows the fence before its HTML block ends."""
        # Many fences without one would take quadratic time.
        if unclosed.get((marker, html_last), -1) >= fence_limit:
            return False
        for last, column, run in closing_runs[bisect(closing_runs, (number + 1, 0, "")) :]:
            if last > html_last:
                break
            if column < fence_limit and run.startswith(marker):
                return True
        unclosed[marker, html_last] = fence_limit
        return False

    def has_open_text() -> bool:
        in_paragraph = bool(paragraph) and paragraph[-1].number not in (html_line, table_text)
        return in_paragraph or in_quote or follows_definition

    def depth_of(line: str) -> int:
        """Return how much deeper the line is than the item it is in."""
        # The indentation of the text of an HTML block means nothing.
        return 0 if in_html_block else indent_of(line) - (inside[-1] if inside else 0)

    def is_indented_code(line: str) -> bool:
        # In a fragment the indentation may come from a list item that starts
        # above it, so it means code only under an item that is in sight.
        if has_open_text() or (body.is_fragment and not inside):
            return False
        return depth_of(line) >= 4

    for number, raw in enumerate(lines[body_start:], start=body_start + 1):
        follows_empty_item, is_empty_item = is_empty_item, False
        if in_html_block and html_end and number > html_last:
            in_html_block = False
            close_paragraph()
        line = raw.expandtabs(4)
        indent = indent_of(line)
        inside = [column for column in containers if column <= indent]

        # A fence, a comment, a table or an HTML block ends with the list item that
        # holds it.
        if len(inside) < len(containers) and not is_blank(raw):
            fence_marker = ""
            in_html_comment = False
            in_table = False
            if in_html_block:
                in_html_block = False
                containers = inside

        if is_blank(raw) and html_end is None:
            in_html_block = False

        if in_html_comment:
            if "-->" in raw:
                in_html_comment = False
            continue

        if fence_marker:
            # The closing run is of the same character and at least as long.
            closing = _RE_FENCE_CLOSE.match(line)
            if closing and closing[1].startswith(fence_marker) and indent < fence_limit:
                fence_marker = ""
            continue

        if is_blank(raw):
            close_paragraph()
            # An item can start with one blank line at most.
            if follows_empty_item:
                containers.pop()
            continue

        base = inside[-1] if inside else 0
        may_open_table = (
            paragraph
            and has_open_text()
            and not in_quote
            and len(inside) == len(containers)
            and indent - base < 4
        )
        if may_open_table and is_delimiter_row(raw):
            # The header is the last line of the paragraph above.
            header = item_text if marker_line == number - 1 else lines[number - 2]
            depth = indent_of(header.expandtabs(4)) - base
            # GitHub's parser takes the spaces before the first `|` of a header that is
            # left of the item's text for a cell.
            is_header = depth < 4 and not (depth < 0 and _RE_INDENTED_ROW.match(header))
            if is_header and not is_tableless and opens_table(header, raw):
                paragraph.pop()
                close_paragraph()
                in_table = True
                continue
            # After such a row without a header GitHub looks for no table in the
            # paragraph.
            is_tableless = True
        # Only now, since a delimiter row right below the supplied lines makes the
        # last of them a table header.
        if number >= body.supplied.stop:
            break
        if is_indented_code(line):
            close_paragraph()
            containers = inside
            continue

        if in_table and _RE_TABLE_ROW.match(raw):
            continue

        # Markers can nest on one line (`- 1. x`). Blank each one out and go on
        # with what the item holds.
        is_item = is_misplaced = False
        while len(inside) < _MAX_NESTING and (item := _RE_LIST_ITEM.match(line)):
            if _RE_HR.match(line) or is_indented_code(line):
                break
            column = item.end() + 1
            text = line[column:]
            is_deep = depth_of(line) >= 4
            # Only an item numbered 1 with text can interrupt a paragraph. After an
            # item of the same list, or below a quote, there is none to interrupt.
            interrupts = has_open_text() and not in_quote and len(inside) == len(containers)
            misnumbered = not is_first(item)
            # More than nine digits make no marker.
            is_number = len(item["number"] or "") > 9
            if item["paren"] or is_blank(text):
                if is_deep or is_number or (interrupts and (misnumbered or is_blank(text))):
                    break
            elif is_number or (is_deep and has_open_text()) or (interrupts and misnumbered):
                is_misplaced = True
                break
            close_paragraph()
            is_item = True
            padding = len(text) - len(text.lstrip())
            if padding < 4:
                column += padding
            inside = containers = [*inside, column]
            line = " " * column + line[column:]
        if is_item:
            marker_line, item_text = number, line
        if in_html_block:
            inside = containers = html_containers
        elif is_blank(line):
            is_empty_item = True
            continue
        if is_indented_code(line):
            continue

        prose = ProseLine(number, raw.strip(), is_badge_or_image_row(line), counts=True)
        aside = prose._replace(counts=False)

        if in_html_block:
            html_line = number
            if is_item or _RE_ADMONITION_OPENER.match(line):
                paragraph.append(aside)
                continue

        if paragraph and table_text == number - 1:
            if len(inside) == len(containers):
                table_text = number
            else:
                close_paragraph()
                containers = inside

        # What CommonMark reads as more of the open text, although it looks like
        # another block, stays in the paragraph but does not count.
        is_deep = depth_of(line) >= 4
        goes_on = is_deep and has_open_text()

        if _RE_ADMONITION_OPENER.match(line):
            if goes_on:
                paragraph.append(aside)
                continue
            close_paragraph()
            containers = [*inside, indent_of(line) + 4]
            continue

        fence = _RE_FENCE_OPEN.match(line)
        if fence or _RE_HTML_COMMENT_OPEN.match(line):
            if goes_on:
                paragraph.append(aside)
            else:
                close_paragraph()
                containers = inside
            if fence is None:
                # The rest of the closing line belongs to the HTML block, so it
                # does not form a paragraph with the line below.
                in_html_comment = not goes_on and "-->" not in line
                continue
            if goes_on:
                continue
            # Four columns deeper than its container a run is code, not a closing
            # fence. An opening fence can be that deep in an HTML block or in a hunk
            # read on its own, and there it sets the base itself.
            base = inside[-1] if inside else 0
            fence_limit = (indent if is_deep or in_html_block else base) + 4
            # A run in an HTML block is no fence by CommonMark. It is meant as one if a
            # closing run follows.
            if not in_html_block or is_closed(fence[1], number):
                fence_marker = fence[1]
            continue

        column_of_text = indent_of(line)
        # The line as the item it is in sees it.
        line = line[indent_of(line) - depth_of(line) :]
        is_tag = _RE_HTML_BLOCK.match(line) is not None
        # A line that is one tag cannot interrupt a paragraph, unless that paragraph is
        # in a quote or an item above.
        is_apart = in_quote or len(inside) < len(containers)
        starts_html = not is_deep and (
            _RE_HTML_INTERRUPTS.match(line) is not None
            or (is_tag and (is_apart or not has_open_text()))
        )
        if in_table and is_tag and not _RE_HTML_INTERRUPTS.match(line):
            continue
        if starts_html and not in_html_block:
            in_html_block = True
            html_end = html_end_of(line)
            html_last = len(lines)
            if html_end:
                # Go on from the end found last time: a search from here for every block
                # would take quadratic time.
                html_last = max(html_ends.get(html_end, 0), number)
                while html_last < len(lines) and not html_end.search(lines[html_last - 1]):
                    html_last += 1
                html_ends[html_end] = html_last
            html_containers = containers = inside
            in_quote = follows_definition = False
            html_line = number

        if _RE_BLOCKQUOTE.match(line) and not (goes_on or in_html_block):
            is_same = quote_line[1] == inside and not is_item
            is_open = is_same and in_quote
            is_next = quote_line[0] == number - 1
            above = quote if is_open or (is_same and is_next) else None
            if above and not is_next:
                above = above._replace(text="")
            close_paragraph()
            containers = inside
            in_quote, quote = read_quote(line, is_open, above)
            quote_line = (number, inside)
            continue

        if is_misplaced or is_tag or classify_non_paragraph(line):
            is_underline = (
                _RE_SETEXT_UNDERLINE.match(line)
                and paragraph
                and has_open_text()
                and not (in_quote or goes_on or is_misplaced or in_html_block)
                and len(inside) == len(containers)
                # The title of a content tab is not the text of a heading.
                and tab_line <= paragraph[0].number
                # A definition can have its destination on a line of its own.
                and not _RE_LINK_DEFINITION.match(" ".join(above.text for above in paragraph))
            )
            if is_underline and html_line < paragraph[0].number == item_line:
                # The lines above are one heading, not wrapped text.
                paragraph[0] = paragraph[0]._replace(counts=False)
            # GitHub takes dashes right below a definition for text.
            is_text = (
                follows_definition
                and not paragraph
                and len(inside) == len(containers)
                and _RE_SETEXT_UNDERLINE.match(line)
            )
            is_block = (
                is_underline
                or starts_html
                or _RE_HEADING.match(line)
                or (_RE_HR.match(line) and not is_text)
            )
            if is_block and not (goes_on or is_misplaced):
                close_paragraph()
                containers = inside
            else:
                if in_table:
                    continue
                if not (paragraph or in_quote or goes_on):
                    containers = inside
                paragraph.append(aside)
            continue

        # A definition cannot interrupt a paragraph, not even one in a quote above.
        if (not has_open_text() or (follows_definition and not paragraph)) and is_link_definition(
            line
        ):
            if paragraph:
                # It follows an HTML block, whose text it is judged with.
                paragraph.append(prose)
                close_paragraph()
            containers = inside
            follows_definition = not in_html_block
            continue

        # GitHub takes any line up to a blank one for a row. Without a `|` it is
        # more likely prose that lacks the blank line, so judge it.
        if in_table and "|" in line:
            continue
        is_tab = _RE_TAB_TITLE.match(line) is not None and not (goes_on or in_html_block)
        if in_table and not (is_tab or in_html_block):
            table_text = number
        in_table = False

        if is_item:
            item_line = number
            # The author asked for a line break after the item's first line.
            if in_html_block or _RE_HARD_BREAK.search(raw):
                prose = aside
        elif number == item_line + 1:
            if starts_html:
                close_paragraph()
            elif paragraph and _RE_ITEM_TEXT_EXEMPTIONS.match(line):
                paragraph[0] = paragraph[0]._replace(counts=False)

        # Below prose the title of a content tab is judged with it.
        if is_tab and not any(above.counts and above.number != item_line for above in paragraph):
            close_paragraph()

        # A line under an open paragraph continues it at any indentation, and
        # the item that paragraph is in stays open.
        if is_tab:
            containers = [*inside, column_of_text + 4]
            in_quote = follows_definition = False
            tab_line, table_text = number, -1
        elif not (paragraph or in_quote or follows_definition):
            containers = inside
        paragraph.append(prose)

    # Flush trailing paragraph
    close_paragraph()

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
    content: object = tool_input.get("content")
    hunks: list[object] = [tool_input]
    listed: object = tool_input.get("edits")
    if isinstance(listed, list):
        hunks.extend(listed)

    edits: list[Replacement] = []
    for hunk in hunks:
        if not isinstance(hunk, dict):
            continue
        old: object = hunk.get("old_string")
        new: object = hunk.get("new_string")
        if isinstance(new, str):
            replace_all = hunk.get("replace_all") is True
            edits.append(Replacement(old if isinstance(old, str) else "", new, replace_all))

    return ToolCall(file_path, content if isinstance(content, str) else None, edits)


def read_target(file_path: str) -> str | None:
    try:
        # A pipe would block the read.
        if not os.path.isfile(file_path):
            return None
        with open(file_path, encoding="utf-8-sig") as target:
            return target.read()
    except (OSError, ValueError):
        return None


def whole(text: str, is_fragment: bool) -> Body:
    return Body(text, range(1, text.count("\n") + 2), 0, is_fragment)


def place_edits(edits: list[Replacement], text: str | None) -> list[Body]:
    """Put each new string into the text of the file, or judge it alone if its place is unknown.

    Every edit applies to the result of the ones before it, as in MultiEdit.
    """
    bodies: list[Body] = []
    for old, new, replace_all in edits:
        if text is None or not old or text.count(old) != 1:
            bodies.append(whole(new, is_fragment=True))
            text = text.replace(old, new) if text and old and replace_all else None
            continue
        above, _, below = text.partition(old)
        text = above + new + below
        first = above.count("\n") + 1
        last = first + new.count("\n")
        # A line break at either end leaves the line beyond it as it was.
        supplied = range(first + new.startswith("\n"), last + 1 - new.endswith("\n"))
        bodies.append(Body(text, supplied, first - 1, is_fragment=False))
    return bodies


def report(message: str) -> None:
    """Write to stderr if possible; a failure must not change the exit code."""
    if sys.stderr is None:
        return
    try:
        print(message, file=sys.stderr, flush=True)
    except OSError:
        # The interpreter flushes stderr again on the way out and would turn a
        # second failure into exit 120.
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stderr.fileno())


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

    try:
        bodies = [] if call.content is None else [whole(call.content, is_fragment=False)]
        bodies += place_edits(call.edits, read_target(call.file_path) if call.edits else None)
        for body in bodies:
            all_violations.extend(find_violations(body))
    except Exception as exc:
        report(f"md-no-hardwrap: this edit could not be checked: {type(exc).__name__}")
        return 1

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
    lines_out.append(
        "If the lines are meant to be a code block, fix the indentation of its fence instead."
    )
    lines_out.append("")
    lines_out.append(f"File: {call.file_path}")
    lines_out.append("Offending paragraphs (line ranges relative to the supplied content):")
    for v in all_violations[:5]:
        lines_out.append(f"  - lines {v.start_line}-{v.end_line}: {truncate(v.text)}")

    if len(all_violations) > 5:
        lines_out.append(f"  - … and {len(all_violations) - 5} more")

    report("\n".join(lines_out))
    return 2


if __name__ == "__main__":
    sys.exit(main())
