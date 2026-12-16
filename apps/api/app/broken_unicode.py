"""Half an emoji (a lone surrogate) is valid inside JSON but has no UTF-8 form: saving, answering or exporting it fails."""
import json
import re

_SURROGATE = re.compile(rb"\\u[dD][89a-fA-F]|\xed[\xa0-\xbf]")
_RAW = re.compile(rb"\xed[\xa0-\xbf][\x80-\xbf]")
# One match takes everything that is fine up to the next half: plain text, whole pairs, and every other escape, an
# escaped backslash before plain "ud83d" included. Possessive, so hostile input cannot make it backtrack.
_ESCAPED = re.compile(
    rb"(?P<fine>(?:[^\\]++|\\u[dD][89abAB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}"
    rb"|\\(?!u[dD][89a-fA-F][0-9a-fA-F]{2}).)*+)(?P<half>\\u[dD][89a-fA-F][0-9a-fA-F]{2})?", re.DOTALL)
_UNSTORABLE = re.compile("[\x00\ud800-\udfff]")

# For regexp_replace on a JSON column: PostgreSQL stores these escapes, but then refuses to read any key of the document.
# The first group keeps escaped backslashes, so that plain text that only looks like an escape is left alone.
POSTGRES_UNREADABLE = (
    r"(?<!\\)((?:\\\\)*)(?:\\u0000|\\u[dD][89abAB][0-9a-fA-F]{2}(?!\\u[dD][c-fC-F])"
    r"|(?<!\\u[dD][89abAB][0-9a-fA-F]{2})\\u[dD][c-fC-F][0-9a-fA-F]{2})")
POSTGRES_READABLE = r"\1\\ufffd"


def replace_lone_surrogates(document: bytes) -> bytes:
    """U+FFFD in their place, as browsers and UTF-8 decoders do. The length stays the same."""
    if not _SURROGATE.search(document) or not json.detect_encoding(document).startswith("utf-8"):
        return document
    document = _RAW.sub(b"\xef\xbf\xbd", document)
    return _ESCAPED.sub(lambda part: part["fine"] + rb"\ufffd" if part["half"] else part[0], document)


def storable(text: str) -> str:
    """For text that did not come in a request, such as a judge's answer: PostgreSQL text holds neither NUL nor half an emoji."""
    return _UNSTORABLE.sub("\ufffd", text)


def loads(document: str | bytes):
    """For JSON columns: rows saved before requests were cleaned still hold lone surrogates."""
    return json.loads(replace_lone_surrogates(document.encode() if isinstance(document, str) else document))
