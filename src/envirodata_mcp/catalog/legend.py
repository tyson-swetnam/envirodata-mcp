"""Text legend from the web map's style JSON, labelled as UI symbology (design §3.3)."""

from __future__ import annotations

from typing import Any

from ..safety.disclaimer import UI_LEGEND_NOTE
from ..safety.sanitize import CAP_NAME, sanitize_cell, sanitize_text

MAX_CLASSES = 60


def _hex(color: Any) -> str | None:
    if not isinstance(color, list | tuple) or len(color) < 3:
        return None
    try:
        r, g, b = (max(0, min(255, int(c))) for c in color[:3])
    except (TypeError, ValueError):
        return None
    out = f"#{r:02x}{g:02x}{b:02x}"
    if len(color) >= 4:
        try:
            a = float(color[3])
            a = a / 255.0 if a > 1 else a
            if a < 1:
                out += f"{round(max(0.0, min(1.0, a)) * 255):02x}"
        except (TypeError, ValueError):
            pass
    return out


def _symbol_colors(sym: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    if not isinstance(sym, dict):
        return out
    fill = sym.get("fill_color")
    if fill is None and isinstance(sym.get("fill"), dict):
        fill = sym["fill"].get("color")
    stroke = sym.get("stroke")
    stroke_color = stroke.get("color") if isinstance(stroke, dict) else None
    if stroke_color is None and sym.get("type") == "line":
        stroke_color = sym.get("color")
    if sym.get("color") is not None and fill is None and stroke_color is None:
        stroke_color = sym.get("color")
    f = _hex(fill)
    s = _hex(stroke_color)
    if f:
        out["fill"] = f
    if s:
        out["stroke"] = s
    if sym.get("type") == "picture":
        out["symbol"] = "picture"
    return out


def build_legend(style: Any, title: str) -> dict[str, Any] | None:
    if not isinstance(style, dict):
        return None
    stype = style.get("type")
    classes: list[dict[str, Any]] = []
    total = 0
    if stype == "categorized":
        cats = [c for c in style.get("categories") or [] if isinstance(c, dict)]
        total = len(cats)
        for c in cats[:MAX_CLASSES]:
            item: dict[str, Any] = {
                "label": sanitize_text(c.get("label") if c.get("label") is not None else c.get("value"),
                                       CAP_NAME),
                "value": sanitize_cell(c.get("value"), CAP_NAME),
            }
            item.update(_symbol_colors(c.get("symbol")))
            classes.append(item)
    elif stype == "graduated":
        ranges = [r for r in style.get("ranges") or [] if isinstance(r, dict)]
        total = len(ranges)
        for r in ranges[:MAX_CLASSES]:
            item = {
                "label": sanitize_text(r.get("label"), CAP_NAME),
                "min": r.get("min") if isinstance(r.get("min"), int | float) else None,
                "max": r.get("max") if isinstance(r.get("max"), int | float) else None,
            }
            item.update(_symbol_colors(r.get("symbol")))
            classes.append(item)
    elif stype == "simple":
        total = 1
        item = {"label": sanitize_text(title, CAP_NAME)}
        sym = style.get("symbol") if isinstance(style.get("symbol"), dict) else {}
        merged = dict(sym)
        if isinstance(style.get("fill"), dict) and "fill_color" not in merged:
            merged["fill_color"] = style["fill"].get("color")
        if isinstance(style.get("stroke"), dict) and "stroke" not in merged:
            merged["stroke"] = style["stroke"]
        item.update(_symbol_colors(merged))
        classes.append(item)
    else:
        return None
    out: dict[str, Any] = {
        "note": UI_LEGEND_NOTE,
        "style_type": stype,
        "classes": classes,
        "classes_total": total,
    }
    attr = style.get("attribute")
    if isinstance(attr, str):
        out["attribute"] = sanitize_text(attr, CAP_NAME)
    return out
