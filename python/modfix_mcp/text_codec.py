"""Lossless text decoding for 3DMigoto INI files that are not UTF-8.

Many community mods ship INI files saved by Chinese/Japanese/Western Windows editors in a
legacy code page (GBK/GB18030, Shift-JIS/cp932, cp1252) or UTF-16. Decoding them as strict
UTF-8 used to abort the whole fix flow with ``UnicodeDecodeError``, and decoding them as
UTF-8 with ``errors="replace"`` silently garbled them (a UTF-16 file turns into text full of
``\\x00``). These helpers detect the encoding, return the text, and let the write gate
encode the edited text back with the *same* encoding so untouched bytes stay byte-identical.

The BOM is kept as a leading ``\\ufeff`` character (never stripped), mirroring how the CST
already treats a UTF-8 BOM, so ``text.encode(encoding) == raw`` for every supported input.

Detection order:

1. UTF-16 only when the file starts with a BOM. BOM-less UTF-16 is never guessed: Python's
   ``utf-16`` codec happily "decodes" any even-length byte string (e.g. a GBK file) into
   garbage without raising, so it can never be used as a blind fallback.
2. Strict UTF-8 (with or without BOM).
3. Legacy code pages. GBK, cp932 and cp1252 overlap heavily (most byte strings are valid in
   more than one of them), so every candidate that decodes losslessly is scored and the most
   plausible one wins. GBK/GB18030 is the default, because Chinese mods are the most common
   non-UTF-8 case; cp932 and cp1252 must show clear evidence to beat it (see
   :func:`_pick_legacy`).
"""

from __future__ import annotations

import unicodedata
from pathlib import Path

# GBK is tried before GB18030 so the reported name matches what most editors call it;
# GB18030 is a strict superset and catches the rest.
_CHINESE_CODECS: tuple[str, ...] = ("gbk", "gb18030")
_JAPANESE_CODEC = "cp932"
_WESTERN_CODEC = "cp1252"

# Full-width CJK punctuation that only appears in real Chinese/Japanese text.
_CJK_PUNCT = frozenset("，。：；！？、（）《》【】“”‘’…—")


class UnsupportedTextEncodingError(ValueError):
    """Raised when bytes cannot be decoded losslessly by any supported encoding."""


def _strict_round_trip(raw: bytes, enc: str) -> str | None:
    """Return the decoded text if ``raw`` decodes *and* re-encodes byte-for-byte, else None."""
    try:
        text = raw.decode(enc, errors="strict")
    except UnicodeDecodeError:
        return None
    # Only accept a decoding that round-trips byte-for-byte; otherwise edits could silently
    # rewrite bytes the user never touched.
    try:
        if text.encode(enc) != raw:
            return None
    except UnicodeEncodeError:
        return None
    return text


def _is_kana(ch: str) -> bool:
    return "\u3040" <= ch <= "\u30ff"


def _is_halfwidth_kana(ch: str) -> bool:
    return "\uff61" <= ch <= "\uff9f"


def _is_cjk_ideograph(ch: str) -> bool:
    return "\u4e00" <= ch <= "\u9fff" or "\u3400" <= ch <= "\u4dbf"


def _in_gb2312(ch: str) -> bool:
    try:
        ch.encode("gb2312")
    except UnicodeEncodeError:
        return False
    return True


def _has_kana_evidence(sjis_text: str) -> bool:
    """Strong cp932 evidence: full-width kana and no half-width katakana.

    GBK Chinese read as cp932 almost always yields half-width katakana (GB2312 lead bytes
    0xA1-0xDF are single-byte katakana in cp932), while real Japanese text nearly always has
    kana. Kana in Shift-JIS need lead bytes 0x82/0x83, which only GBK's rare extension area
    and almost no Western text use, so this check is safe to run first.
    """
    if any(_is_halfwidth_kana(ch) for ch in sjis_text):
        return False
    return any(_is_kana(ch) for ch in sjis_text)


def _looks_common_chinese(chinese_text: str) -> bool:
    """Strong GBK evidence: every non-ASCII character is GB2312 punctuation or a level-1 hanzi.

    Level-1 hanzi (the 3755 everyday characters, lead bytes 0xB0-0xD7) cover nearly all real
    Chinese text. Shift-JIS kanji/kana and Western accented letters read as GBK land in the
    extension area or in GB2312 level 2 instead (lower-case accents are bytes 0xE0-0xFF), so a
    text made only of punctuation and level-1 hanzi is Chinese even when it is short, like
    "X版" (cp1252 would read those two bytes as "°æ").
    """
    saw_hanzi = False
    for ch in chinese_text:
        if ord(ch) < 0x80:
            continue
        try:
            b = ch.encode("gb2312")
        except UnicodeEncodeError:
            return False
        if len(b) != 2 or not 0xA1 <= b[1] <= 0xFE:
            return False
        if 0xB0 <= b[0] <= 0xD7:
            saw_hanzi = True
        elif not 0xA1 <= b[0] <= 0xA9:
            return False
    return saw_hanzi


def _looks_japanese_kanji_only(sjis_text: str, chinese_text: str | None) -> bool:
    """Weak cp932 evidence for kanji-only text without kana.

    Shift-JIS byte pairs land in GBK's extension area, real Chinese text stays inside GB2312,
    so cp932 wins when the GBK reading is mostly rare characters outside GB2312.
    """
    if any(_is_halfwidth_kana(ch) for ch in sjis_text):
        return False
    if chinese_text is None:
        return True
    if any(ch in _CJK_PUNCT for ch in chinese_text):
        return False
    hanzi = [ch for ch in chinese_text if _is_cjk_ideograph(ch)]
    if not hanzi:
        return False
    rare = sum(1 for ch in hanzi if not _in_gb2312(ch))
    return rare * 2 > len(hanzi)


def _looks_western(latin_text: str, chinese_text: str | None) -> bool:
    """cp1252 wins over GBK only when the non-ASCII characters look like accented words.

    In a Western text every non-ASCII character is a Latin letter or common punctuation, and
    accented letters sit inside ASCII words in short runs ("Größe", "café"). GBK Chinese read
    as cp1252 gives long runs of accented letters ("ÖÐÎÄ") detached from ASCII words.
    """
    if chinese_text is not None and any(ch in _CJK_PUNCT for ch in chinese_text):
        return False
    n = len(latin_text)
    i = 0
    saw_non_ascii = False
    while i < n:
        if ord(latin_text[i]) < 0x80:
            i += 1
            continue
        saw_non_ascii = True
        j = i
        while j < n and ord(latin_text[j]) >= 0x80:
            ch = latin_text[j]
            cat = unicodedata.category(ch)
            if not (cat.startswith(("L", "P")) or cat in ("Zs", "Sc", "So", "Sm")):
                return False
            j += 1
        run = latin_text[i:j]
        letters_in_run = any(unicodedata.category(ch).startswith("L") for ch in run)
        if letters_in_run:
            if len(run) > 2:
                return False
            before = latin_text[i - 1] if i > 0 else ""
            after = latin_text[j] if j < n else ""
            if not (before.isascii() and before.isalpha()) and not (
                after.isascii() and after.isalpha()
            ):
                return False
        i = j
    return saw_non_ascii


def _pick_legacy(raw: bytes) -> tuple[str, str] | None:
    """Pick among the legacy code pages that decode ``raw`` losslessly.

    Strong evidence is checked before weak evidence, in this order:

    1. cp932 with kana and no half-width katakana (``; テスト用`` must not become cp1252
       ``; ƒeƒXƒg—p`` just because every trail byte is an ASCII letter);
    2. GBK made only of GB2312 punctuation and level-1 hanzi (``; X版`` must not become
       cp1252 ``; X°æ``);
    3. cp1252 accented letters inside ASCII words (``Française`` is also valid GBK/cp932);
    4. cp932 kanji-only text whose GBK reading is mostly rare characters;
    5. otherwise GBK/GB18030, then cp932, then cp1252.

    Whatever wins, the caller still gets a byte-exact round trip.
    """
    chinese: tuple[str, str] | None = None
    for enc in _CHINESE_CODECS:
        text = _strict_round_trip(raw, enc)
        if text is not None:
            chinese = (text, enc)
            break
    chinese_text = chinese[0] if chinese else None
    sjis_text = _strict_round_trip(raw, _JAPANESE_CODEC)
    latin_text = _strict_round_trip(raw, _WESTERN_CODEC)

    if sjis_text is not None and _has_kana_evidence(sjis_text):
        return sjis_text, _JAPANESE_CODEC
    if chinese is not None and _looks_common_chinese(chinese[0]):
        return chinese
    if latin_text is not None and _looks_western(latin_text, chinese_text):
        return latin_text, _WESTERN_CODEC
    if sjis_text is not None and _looks_japanese_kanji_only(sjis_text, chinese_text):
        return sjis_text, _JAPANESE_CODEC

    if chinese is not None:
        return chinese
    if sjis_text is not None:
        return sjis_text, _JAPANESE_CODEC
    if latin_text is not None:
        return latin_text, _WESTERN_CODEC
    return None


def decode_text_bytes(raw: bytes) -> tuple[str, str]:
    """Decode ``raw`` and return ``(text, encoding)`` such that ``text.encode(encoding) == raw``."""
    if raw.startswith(b"\xff\xfe"):
        text = _strict_round_trip(raw, "utf-16-le")
        if text is not None:
            return text, "utf-16-le"
    elif raw.startswith(b"\xfe\xff"):
        text = _strict_round_trip(raw, "utf-16-be")
        if text is not None:
            return text, "utf-16-be"

    text = _strict_round_trip(raw, "utf-8")
    if text is not None:
        return text, "utf-8"

    picked = _pick_legacy(raw)
    if picked is not None:
        return picked

    raise UnsupportedTextEncodingError(
        "unsupported_text_encoding: file is not valid UTF-8, UTF-16 (with BOM), GBK, "
        "GB18030, Shift-JIS (cp932) or cp1252"
    )


def decode_text_lenient(raw: bytes) -> tuple[str, str]:
    """Like :func:`decode_text_bytes`, but never raises: read-only callers get best-effort text.

    For read paths (scan, keybind audit, 3D preview, catalog harvest) that only need to parse
    the INI, not write it back. Falls back to replacement characters when no supported
    encoding round-trips, keeping the UTF-16 decoder when the file has a UTF-16 BOM.
    """
    try:
        return decode_text_bytes(raw)
    except UnsupportedTextEncodingError:
        pass
    if raw.startswith(b"\xff\xfe"):
        return raw.decode("utf-16-le", errors="replace"), "utf-16-le"
    if raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16-be", errors="replace"), "utf-16-be"
    return raw.decode("utf-8", errors="replace"), "utf-8"


def read_text_lenient(path: str | Path) -> str:
    """Read an INI file as text for read-only parsing, detecting its encoding."""
    return decode_text_lenient(Path(path).read_bytes())[0]


def encode_text(text: str, encoding: str) -> bytes:
    """Encode ``text`` with ``encoding`` strictly (raises ``UnicodeEncodeError`` if impossible)."""
    return text.encode(encoding or "utf-8", errors="strict")
