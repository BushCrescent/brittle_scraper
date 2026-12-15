"""Locate keyword matches in the captured text, independently of model judgments."""

from itertools import chain
import re

from grade import TERM


BLANK_LINE = re.compile(r"(?:\r?\n[ \t]*)+\r?\n")


def paragraph_locations(body):
    """Yield paragraph number, original text and first line, all one-based."""
    start = 0
    ordinal = 0
    first_line = 1
    separators = (m.span() for m in BLANK_LINE.finditer(body))
    for end, following in chain(separators, [(len(body), len(body))]):
        block = body[start:end]
        text = block.strip("\r\n")
        if text.strip():
            ordinal += 1
            leading = len(block) - len(block.lstrip("\r\n"))
            yield ordinal, text, first_line + block.count("\n", 0, leading)
        first_line += body.count("\n", start, following)
        start = following


def locate(mention, *, source_kind, basis, author=None, paragraph_number=None, start_line=None,
           file_path=None, reviewed_line=None, review_side=None, review_url=None, blame_url=None, automated=False):
    occurrences = []
    for index, line in enumerate(re.split(r"\r\n?|\n", mention)):
        for match in TERM.finditer(line):
            occurrences.append({
                "line_text": line,
                "matched_text": match.group(),
                "line_number": start_line + index if start_line is not None else None,
                "paragraph_line": index + 1,
                "column_number": match.start() + 1,
            })
    return {
        "source_kind": source_kind, "basis": basis, "author": author,
        "automated": automated or bool(author and author.endswith("[bot]")),
        "paragraph_number": paragraph_number, "file_path": file_path,
        "reviewed_line": reviewed_line, "review_side": review_side,
        "review_url": review_url, "blame_url": blame_url, "occurrences": occurrences,
    }


def for_paragraph(body, number, mention, kind, metadata):
    first = next((line for n, text, line in paragraph_locations(body)
                  if n == number and text == mention), None)
    return locate(mention, source_kind=kind, paragraph_number=number, start_line=first, **metadata)


def saved_provenance(category, mention, context):
    if context == "GitHub search excerpt only":
        return locate(mention, source_kind="search_excerpt", basis="Search excerpt")
    return locate(mention, source_kind=category, basis="Saved paragraph")
