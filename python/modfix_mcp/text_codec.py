"""Lossless text decoding for 3DMigoto INI files that are not UTF-8.

Many community mods ship INI files saved by Chinese/Japanese Windows editors in a legacy
code page (GBK/GB18030) or UTF-16. Decoding them as strict UTF-8 used to abort the whole
fix flow with ``UnicodeDecodeError``. These helpers detect the encoding, return the text,
and let the write gate encode the edited text back with the *same* encoding so untouched
bytes stay byte-identical.

The BOM is kept as a leading ``\\ufeff`` character (never stripped), mirroring how the CST
already treats a UTF-8 BOM, so ``text.encode(encoding) == raw`` for every supported input.
"""

from __future__ import annotations

# Ordered by preference. GBK is tried before GB18030 so the reported name matches what
# most editors call it; GB18030 is a strict superset and catches the rest.
_LEGACY_FALLBACKS: tuple[str, ...] = ("gbk", "gb18030")


class UnsupportedTextEncodingError(ValueError):
    """Raised when bytes cannot be decoded losslessly by any supported encoding."""


def decode_text_bytes(raw: bytes) -> tuple[str, str]:
    """Decode ``raw`` and return ``(text, encoding)`` such that ``text.encode(encoding) == raw``."""
    candidates: list[str] = []
    if raw.startswith(b"\xff\xfe"):
        candidates.append("utf-16-le")
    elif raw.startswith(b"\xfe\xff"):
        candidates.append("utf-16-be")
    candidates.append("utf-8")
    candidates.extend(_LEGACY_FALLBACKS)

    for enc in candidates:
        try:
            text = raw.decode(enc, errors="strict")
        except UnicodeDecodeError:
            continue
        # Only accept a decoding that round-trips byte-for-byte; otherwise edits could
        # silently rewrite bytes the user never touched.
        try:
            if text.encode(enc) != raw:
                continue
        except UnicodeEncodeError:
            continue
        return text, enc

    raise UnsupportedTextEncodingError(
        "unsupported_text_encoding: file is not valid UTF-8, UTF-16 (with BOM), GBK or GB18030"
    )


def encode_text(text: str, encoding: str) -> bytes:
    """Encode ``text`` with ``encoding`` strictly (raises ``UnicodeEncodeError`` if impossible)."""
    return text.encode(encoding or "utf-8", errors="strict")
