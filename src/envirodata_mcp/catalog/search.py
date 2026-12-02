"""Catalog search ranking over title, table name, group path and description (local only)."""

from __future__ import annotations

import re
from dataclasses import dataclass

from .store import Catalog, LayerRecord

_TOKEN = re.compile(r"[a-z0-9]+")
SNIPPET_CAP = 200


def _tokens(s: str) -> list[str]:
    return _TOKEN.findall(s.lower())


@dataclass
class Hit:
    layer: LayerRecord
    score: float
    snippet: str


def _snippet(text: str, terms: list[str]) -> str:
    if not text:
        return ""
    low = text.lower()
    pos = -1
    for t in terms:
        pos = low.find(t)
        if pos >= 0:
            break
    start = max(0, pos - 60) if pos > 0 else 0
    snip = text[start : start + SNIPPET_CAP]
    if start > 0:
        snip = "…" + snip[1:]
    if start + SNIPPET_CAP < len(text):
        snip = snip[:-1] + "…"
    return snip


def score_layer(rec: LayerRecord, query: str, terms: list[str]) -> float:
    if not terms:
        return 1.0
    title = rec.title.lower()
    name = rec.name.lower()
    group = " ".join(rec.group_path).lower()
    desc = rec.description_text.lower()
    title_toks = set(_tokens(title))
    name_toks = set(_tokens(name.replace("_", " ")))
    group_toks = set(_tokens(group))
    desc_toks = set(_tokens(desc))
    score = 0.0
    q = query.strip().lower()
    if q and q == title:
        score += 20
    elif q and q in title:
        score += 8
    if q and q == name:
        score += 20
    matched = 0
    for t in terms:
        hit = False
        if t in title_toks:
            score += 5
            hit = True
        elif any(tok.startswith(t) for tok in title_toks) and len(t) >= 3:
            score += 3
            hit = True
        if t in name_toks or (len(t) >= 3 and t in name):
            score += 2
            hit = True
        if t in group_toks:
            score += 2
            hit = True
        if t in desc_toks:
            score += 1
            hit = True
        matched += hit
    if matched < len(terms):
        # Require every term to match somewhere.
        return 0.0
    return score


def search(
    catalog: Catalog,
    *,
    query: str | None,
    category: str | None,
    group: str | None,
    geometry: str | None,
    downloadable: bool | None,
) -> list[Hit]:
    terms = _tokens(query or "")
    hits: list[Hit] = []
    for rec in catalog.layers:
        if category is not None and rec.category != category:
            continue
        if group is not None and group.lower() not in " / ".join(rec.group_path).lower():
            continue
        if geometry is not None and rec.geometry_class != geometry:
            continue
        if downloadable is not None and rec.downloadable != downloadable:
            continue
        s = score_layer(rec, query or "", terms)
        if s <= 0:
            continue
        hits.append(Hit(rec, s, _snippet(rec.description_text, terms)))
    hits.sort(key=lambda h: (-h.score, h.layer.hidden, h.layer.id or 10**9, h.layer.name))
    return hits
