"""Offline syntax highlighting for the saved code excerpts."""

from functools import lru_cache
from html import escape
from pathlib import PurePosixPath
import re

from pygments.lexers import get_lexer_by_name, get_lexer_for_filename
from pygments.token import Comment, Keyword, Name, Number, String
from pygments.util import ClassNotFound


# The light editor palette also needs to be legible on red and green diff lines.
SYNTAX_CSS = (
    ".syn-key{color:#0000aa}.syn-type{color:#176579}.syn-call{color:#6c501d}"
    ".syn-str{color:#a31515}.syn-num{color:#075f49}.syn-comment{color:#236525}"
    ".syn-attr{color:#6f2e85}"
)


@lru_cache(maxsize=128)
def lexer_for(filename):
    suffix = PurePosixPath(filename).suffix.lower()
    if not filename or suffix in {".jj", ".jjt"}:
        return get_lexer_by_name("java")
    if suffix == ".gradle":
        return get_lexer_by_name("groovy")
    try:
        return get_lexer_for_filename(filename)
    except ClassNotFound:
        return get_lexer_by_name("text")


CALL_PAREN = re.compile(r"[ \t]*\(")


def token_style(token, value, source, end):
    if token in Comment:
        return "comment"
    if token in String:
        return "str"
    if token in Number:
        return "num"
    if token in Keyword or token in Name.Tag:
        return "key"
    if token in Name.Decorator:
        return "attr"
    if token in Name.Class or token in Name.Exception:
        return "type"
    if token in Name.Function or (token in Name and CALL_PAREN.match(source, end)):
        return "call"
    if token is Name and value[:1].isupper() and not value.isupper():
        return "type"
    if token in Name.Attribute:
        return "attr"
    return ""


def syntax_lines(lines, path):
    """Lex an entire version together so multiline strings and comments retain their color."""
    source = "\n".join(lines)
    lexer = lexer_for(PurePosixPath(path).name)
    result = [[]]
    for offset, token, value in lexer.get_tokens_unprocessed(source):
        style = token_style(token, value, source, offset + len(value))
        for index, piece in enumerate(value.split("\n")):
            if index:
                result.append([])
            if piece:
                result[-1].append((style, piece))
    return result


def render_tokens(tokens, edits=()):
    """Apply syntax colors and the character ranges emphasized by the inline diff."""
    parts = []
    offset = 0
    for style, value in tokens:
        end = offset + len(value)
        start = offset
        pieces = []
        for left, right in edits:
            left, right = max(offset, left), min(end, right)
            if left < right:
                pieces.append(escape(value[start-offset:left-offset]))
                pieces.append("<b>" + escape(value[left-offset:right-offset]) + "</b>")
                start = right
        pieces.append(escape(value[start-offset:]))
        content = "".join(pieces)
        parts.append(f'<span class="syn-{style}">{content}</span>' if style else content)
        offset = end
    return "".join(parts)


def highlight_code(source, path=""):
    return "\n".join(render_tokens(line) for line in syntax_lines(source.split("\n"), path))
