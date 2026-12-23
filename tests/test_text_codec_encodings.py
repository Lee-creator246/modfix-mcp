"""Encoding detection for non-UTF-8 INI files (UTF-16 BOM, GBK, Shift-JIS, cp1252)."""

from __future__ import annotations

import pytest
from modfix_mcp.text_codec import (
    UnsupportedTextEncodingError,
    decode_text_bytes,
    decode_text_lenient,
)

CASES = [
    ("[TextureOverrideBody]\r\n; 角色身体贴图，修复后版本\r\nhash = 1234abcd\r\n", "gbk"),
    ("; 设置按键\r\nkey = VK_F1\r\n", "gbk"),
    ("; 中\r\n", "gbk"),
    ("; 武器\r\n", "gbk"),
    ("; 和服の切り替え\r\nkey = VK_F2\r\n", "cp932"),
    ("; 衣装切替（ボタン）\r\n", "cp932"),
    ("; 設定\r\n", "cp932"),
    ("; Größe der Textur\r\n", "cp1252"),
    ("; café crème — très bien\r\n", "cp1252"),
    ("[KeyFrançaise]\r\n", "cp1252"),
    ("; 90°C\r\n", "cp1252"),
    ("; スカート\r\n", "cp932"),
    # Review samples that used to be misread as cp1252 ("; ƒeƒXƒg—p" and "; X°æ").
    ("; テスト用\r\n", "cp932"),
    ("; X版\r\n", "gbk"),
]


@pytest.mark.parametrize(("text", "enc"), CASES)
def test_legacy_code_pages_are_detected_and_round_trip(text: str, enc: str) -> None:
    raw = text.encode(enc)
    decoded, detected = decode_text_bytes(raw)
    assert detected == enc
    assert decoded == text
    assert decoded.encode(detected) == raw


@pytest.mark.parametrize("enc", ["utf-16-le", "utf-16-be"])
def test_utf16_with_bom_is_detected(enc: str) -> None:
    raw = "\ufeff[A]\r\n; 注释\r\nkey = VK_F3\r\n".encode(enc)
    decoded, detected = decode_text_bytes(raw)
    assert detected == enc
    assert "\x00" not in decoded
    assert decoded.encode(detected) == raw


def test_even_length_gbk_is_never_read_as_bomless_utf16() -> None:
    raw = "; 中文\r\nhash = 1234abcde\r\n".encode("gbk")
    assert len(raw) % 2 == 0
    decoded, detected = decode_text_bytes(raw)
    assert detected == "gbk"
    assert "hash = 1234abcde" in decoded


def test_undecodable_bytes_raise_strict_but_not_lenient() -> None:
    raw = b"[A]\r\n\x81\x8d\x8f\x90\x9d\xff\r\n"
    with pytest.raises(UnsupportedTextEncodingError):
        decode_text_bytes(raw)
    text, enc = decode_text_lenient(raw)
    assert enc == "utf-8"
    assert text.startswith("[A]")
