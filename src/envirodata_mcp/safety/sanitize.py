"""``sanitize_text``: the single function every server string passes through (design §2.4).

Steps: HTML -> text (HTMLParser; drops <script>/<style> contents; entities unescaped once),
Unicode NFC, tabs/newlines -> spaces, removal of every Cc/Cf character (bidi controls,
zero-width characters, tag characters) and of lone surrogates (Cs, which cannot be encoded
as UTF-8 and would break the stdio transport), whitespace collapse, truncation with a marker.

Only real HTML markup is removed. Attribute cells often carry lab qualifiers such as
``<MDL``, ``ND<PQL`` or ``>MCL``; a "tag" whose name is not an HTML element (or whose
valueless attributes are not HTML boolean attributes, as in ``a<b and c>d``) is kept as
literal text.
"""

from __future__ import annotations

import html as _html
import re
import unicodedata
from html.parser import HTMLParser
from typing import Any

# Caps (local choice, design §2.4).
CAP_CELL = 500
CAP_NAME = 255
CAP_DESCRIPTION = 2000
CAP_MESSAGE = 300
CAP_PREVIEW = 80

_INLINE_TAGS = frozenset(
    {"a", "abbr", "b", "bdi", "bdo", "cite", "code", "em", "font", "i", "kbd", "mark", "q", "s",
        "small", "span", "strong", "sub", "sup", "u", "var", "wbr"}
)
_DROP_CONTENT = frozenset({"script", "style"})
# HTML element names (HTML living standard plus common legacy ones). Anything else that looks
# like a tag is literal text.
_HTML_ELEMENTS = frozenset(
    [
        "a", "abbr", "acronym", "address", "area", "article", "aside", "audio", "b", "base", "basefont", "bdi", "bdo",
        "big", "blink", "blockquote", "body", "br", "button", "canvas", "caption", "center", "cite", "code", "col",
        "colgroup", "data", "datalist", "dd", "del", "details", "dfn", "dialog", "dir", "div", "dl", "dt", "em",
        "embed", "fieldset", "figcaption", "figure", "font", "footer", "form", "frame", "frameset", "h1", "h2", "h3",
        "h4", "h5", "h6", "head", "header", "hgroup", "hr", "html", "i", "iframe", "img", "input", "ins", "kbd",
        "label", "legend", "li", "link", "main", "map", "mark", "marquee", "menu", "meta", "meter", "nav", "nobr",
        "noembed", "noframes", "noscript", "object", "ol", "optgroup", "option", "output", "p", "param", "picture",
        "pre", "progress", "q", "rp", "rt", "ruby", "s", "samp", "script", "search", "section", "select", "slot",
        "small", "source", "span", "strike", "strong", "style", "sub", "summary", "sup", "svg", "table", "tbody", "td",
        "template", "textarea", "tfoot", "th", "thead", "time", "title", "tr", "track", "tt", "u", "ul", "var", "video",
        "wbr",
    ]
)
_BOOLEAN_ATTRS = frozenset(
    [
        "allowfullscreen", "async", "autofocus", "autoplay", "checked", "controls", "default", "defer", "disabled",
        "formnovalidate", "hidden", "inert", "ismap", "itemscope", "loop", "multiple", "muted", "nomodule",
        "novalidate", "nowrap", "open", "playsinline", "readonly", "required", "reversed", "selected",
    ]
)
_WS = re.compile(r"\s+")


def _is_markup(tag: str, attrs: Any = ()) -> bool:
    """True for real HTML markup; False for tag-like text such as ``<MDL, Lead >``."""
    if tag not in _HTML_ELEMENTS and ":" not in tag:  # o:p etc. (Word-pasted HTML) is markup
        return False
    for name, value in attrs or ():
        if value is None and name not in _BOOLEAN_ATTRS and not name.startswith(("data-", "aria-")):
            return False
    return True


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth = 0
        self._endtag_at = -1

    def _literal(self, raw: str | None) -> None:
        if raw and not self._skip_depth:
            self.parts.append(_html.unescape(raw))

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if not _is_markup(tag, attrs):
            self._literal(self.get_starttag_text())
        elif tag in _DROP_CONTENT:
            self._skip_depth += 1
        elif tag not in _INLINE_TAGS:
            self.parts.append(" ")

    def handle_startendtag(self, tag: str, attrs: Any) -> None:
        if not _is_markup(tag, attrs):
            self._literal(self.get_starttag_text())
        elif tag not in _INLINE_TAGS:
            self.parts.append(" ")

    def parse_endtag(self, i: int) -> int:  # remember where the raw end tag starts
        self._endtag_at = i
        return super().parse_endtag(i)

    def _raw_endtag(self, tag: str) -> str:
        i = self._endtag_at
        if 0 <= i < len(self.rawdata) and self.rawdata.startswith("</", i):
            j = self.rawdata.find(">", i + 2)
            if j > 0:
                return self.rawdata[i : j + 1]
        return f"</{tag}>"

    def handle_endtag(self, tag: str) -> None:
        if not _is_markup(tag):
            self._literal(self._raw_endtag(tag))
        elif tag in _DROP_CONTENT:
            self._skip_depth = max(0, self._skip_depth - 1)
        elif tag not in _INLINE_TAGS:
            self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self.parts.append(data)

    # Comments, declarations and processing instructions produce no text.
    def handle_comment(self, data: str) -> None:  # pragma: no cover - trivial
        return

    def unknown_decl(self, data: str) -> None:  # pragma: no cover - trivial
        return


def html_to_text(s: str) -> str:
    """Convert (possibly malformed) HTML to text. Entities are unescaped exactly once."""
    if "<" not in s and "&" not in s:
        return s
    p = _TextExtractor()
    try:
        p.feed(s)
        # An unterminated tag-like remainder (for example "x<y") stays in rawdata after
        # feed(); keep it as literal text instead of silently dropping data.
        rest = p.rawdata
        if rest and not p._skip_depth:
            p.parts.append(_html.unescape(rest))
    except Exception:  # noqa: BLE001 - malformed markup must never raise
        return s
    return "".join(p.parts)


def _strip_controls(s: str) -> str:
    s = s.replace("\t", " ").replace("\r", " ").replace("\n", " ")
    return "".join(ch for ch in s if unicodedata.category(ch) not in ("Cc", "Cf", "Cs"))


def sanitize_text(s: Any, cap: int = CAP_NAME, *, html: bool = True) -> str | None:
    """Return a safe, capped text version of a server string. ``None`` stays ``None``."""
    if s is None:
        return None
    if not isinstance(s, str):
        s = str(s)
    if html:
        s = html_to_text(s)
    s = unicodedata.normalize("NFC", s)
    s = _strip_controls(s)
    s = _WS.sub(" ", s).strip()
    if cap is not None and len(s) > cap:
        extra = len(s) - cap
        s = s[:cap] + f"…[truncated {extra} chars]"
    return s


def sanitize_cell(value: Any, cap: int = CAP_CELL) -> Any:
    """Attribute cells: strings are sanitized; numbers, booleans and null pass through."""
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, str):
        return sanitize_text(value, cap)
    if isinstance(value, list | tuple):
        return [sanitize_cell(v, cap) for v in value][:50]
    if isinstance(value, dict):
        return {sanitize_text(str(k), CAP_NAME): sanitize_cell(v, cap) for k, v in list(value.items())[:50]}
    return sanitize_text(str(value), cap)


def sanitize_row(row: dict[str, Any], cap: int = CAP_CELL) -> dict[str, Any]:
    return {sanitize_text(str(k), CAP_NAME) or "": sanitize_cell(v, cap) for k, v in row.items()}
