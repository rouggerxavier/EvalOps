"""Half an emoji (a lone surrogate) is valid inside JSON but has no UTF-8 form: saving, answering or exporting it fails."""
import json
import re

_SURROGATE = re.compile(rb"\\u[dD][89a-fA-F]|\xed[\xa0-\xbf]")
# Walks escape by escape, so that a whole pair and an escaped backslash before plain "ud83d" are left alone.
_ESCAPE = re.compile(
    rb"\\u[dD][89abAB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}"
    rb"|(?P<escaped>\\u[dD][89a-fA-F][0-9a-fA-F]{2})|\\.|(?P<raw>\xed[\xa0-\xbf][\x80-\xbf])", re.DOTALL)


def replace_lone_surrogates(document: bytes) -> bytes:
    """U+FFFD in their place, as browsers and UTF-8 decoders do. The length stays the same."""
    if not _SURROGATE.search(document):
        return document
    return _ESCAPE.sub(lambda found: rb"\ufffd" if found["escaped"] else b"\xef\xbf\xbd" if found["raw"] else found[0], document)


def loads(document: str | bytes):
    """For JSON columns: rows saved before requests were cleaned still hold lone surrogates."""
    return json.loads(replace_lone_surrogates(document.encode() if isinstance(document, str) else document))
