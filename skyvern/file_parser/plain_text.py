from __future__ import annotations

import codecs


def decode_plain_text(data: bytes) -> str | None:
    """The text that the bytes hold, None when they hold none that can be read as it is."""
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16", errors="replace")
    if b"\0" in data or data.startswith(b"{\\rtf"):
        return None
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("utf-8-sig", errors="replace")
    special_characters = len(text) - len(text.encode("ascii", errors="ignore"))
    if text.count("\ufffd") * 2 > special_characters:
        # An older Windows file. Guessing among all encodings reads the pound sign of a short text as Japanese.
        text = data.decode("cp1252", errors="replace")
    return text
