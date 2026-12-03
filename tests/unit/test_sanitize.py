"""sanitize_text exactly per design §2.4."""

from __future__ import annotations

import unicodedata

import pytest

from envirodata_mcp.safety.sanitize import (
    CAP_CELL,
    html_to_text,
    sanitize_cell,
    sanitize_row,
    sanitize_text,
)


def test_regression_less_than_10000_ha():
    # Layer 325's phrase: the old regex strip_html ('<[^>]+>' before unescape) ate this text.
    assert sanitize_text("<p>Large Natural Areas < 10,000 ha</p>", 2000) == "Large Natural Areas < 10,000 ha"
    assert sanitize_text("Large Natural Areas &lt; 10,000 ha", 2000) == "Large Natural Areas < 10,000 ha"


def test_entities_unescaped_exactly_once():
    assert sanitize_text("a &amp;lt;b&amp;gt; c") == "a &lt;b&gt; c"
    assert sanitize_text("Fish &amp; Wildlife") == "Fish & Wildlife"


def test_script_and_style_dropped():
    assert sanitize_text("<p>ok<script>alert('x')</script> <style>p{color:red}</style>fine</p>") == "ok fine"
    assert sanitize_text("<script>never closed") == ""


def test_malformed_markup_survives():
    assert sanitize_text("<p>unclosed <b>bold <i>x") == "unclosed bold x"
    assert sanitize_text("x<y and a<b") == "x<y and a<b"
    assert sanitize_text("<div class='a") == "<div class='a"
    assert sanitize_text("</p></p>text<br/>more") == "text more"


def test_bidi_zero_width_and_tag_characters_removed():
    s = "safe‮txt.exe⁦x⁩​‌‍﻿" + "".join(chr(c) for c in (0xE0041, 0xE0062, 0xE007F))
    out = sanitize_text(s)
    assert out == "safetxt.exex"
    for ch in out:
        assert unicodedata.category(ch) not in ("Cc", "Cf")


def test_controls_and_whitespace():
    assert sanitize_text("a\tb\nc\r\nd\x00e\x07f   g") == "a b c def g"


def test_nfc_normalization():
    decomposed = "Española"
    assert sanitize_text(decomposed) == "Española"
    assert unicodedata.is_normalized("NFC", sanitize_text(decomposed))


def test_cap_and_marker():
    s = "x" * 30
    assert sanitize_text(s, 10) == "x" * 10 + "…[truncated 20 chars]"
    assert sanitize_text("short", 10) == "short"


def test_none_and_non_strings():
    assert sanitize_text(None) is None
    assert sanitize_text(12) == "12"
    assert sanitize_cell(5) == 5 and sanitize_cell(2.5) == 2.5 and sanitize_cell(True) is True
    assert sanitize_cell(None) is None
    assert sanitize_cell("y" * 600) == "y" * CAP_CELL + "…[truncated 100 chars]"


def test_row_keys_and_values():
    row = sanitize_row({"Name‮": "<b>Fake</b>", "n": 3})
    assert row == {"Name": "Fake", "n": 3}


def test_html_to_text_plain_passthrough():
    assert html_to_text("plain") == "plain"
    assert html_to_text("a <b>b</b> c") == "a b c"


@pytest.mark.parametrize("cell,expected", [
    ("Arsenic <MDL, Lead >MCL", "Arsenic <MDL, Lead >MCL"),
    ("ND<PQL and >0", "ND<PQL and >0"),
    ("<RL (J flag) result>5", "<RL (J flag) result>5"),
    ("a<b and c>d", "a<b and c>d"),
    ("a</MCL>b", "a</MCL>b"),
    ("<FOO/>bar", "<FOO/>bar"),
    ("<p>Real <b>markup</b></p><o:p></o:p>", "Real markup"),
    ('<a href="https://example.invalid">link</a> &amp; <input disabled>', "link &"),
])
def test_lab_qualifiers_are_not_tags(cell, expected):
    assert sanitize_text(cell) == expected


def test_lone_surrogates_removed():
    import json

    value = json.loads('"a\\ud800b\\udfffc"')
    assert sanitize_text(value) == "abc"
    sanitize_text(value).encode("utf-8")  # must be encodable for the stdio transport
    assert sanitize_row({json.loads('"k\\ud800"'): value}) == {"k": "abc"}
