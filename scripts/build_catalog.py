#!/usr/bin/env python3
"""Build a metadata-only layer catalog for EnviroData-NM.

Sources (all public, unauthenticated GETs, ~1 req/s):
  - /explore/            layer tree: ids, table names, titles, group path, style, description
  - /ogc/layers          PostGIS table catalog: geometry type, srid, unique column
  - /data/x?group_id=N   root group pages: which layers have a download button

Holds metadata only (no feature data), per the site's Terms.

Usage:
  python3 -I scripts/build_catalog.py [-o docs/catalog/layers.json] [--explore-html FILE]
"""
from __future__ import annotations

import argparse
import html
import json
import re
import sys
import time
import urllib.request
from html.parser import HTMLParser

BASE = "https://envirodata-nm.unm.edu"
UA = "envirodata-mcp-catalog/0.1 (+metadata only)"
_last = 0.0


def get(path: str) -> str:
    global _last
    wait = 1.0 - (time.monotonic() - _last)
    if wait > 0:
        time.sleep(wait)
    req = urllib.request.Request(BASE + path, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        body = r.read().decode("utf-8", "replace")
    _last = time.monotonic()
    return body


def strip_html(s: str) -> str:
    s = re.sub(r"<[^>]+>", " ", s or "")
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


class ExploreParser(HTMLParser):
    """Walks the /explore/ layer tree, tracking nested div.layer-group[data-group-id]."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.div_stack: list[int | None] = []  # group id for group divs, else None
        self.group_names: dict[int, str] = {}
        self.group_parent: dict[int, int | None] = {}
        self.pending_group_name: int | None = None  # group whose header <span> is next
        self.in_header_span = False
        self.layers: dict[int, dict] = {}
        self.descriptions: dict[int, str] = {}

    def current_groups(self) -> list[int]:
        return [g for g in self.div_stack if g is not None]

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        cls = a.get("class", "") or ""
        if tag == "div":
            gid = None
            if "layer-group" in cls.split() and a.get("data-group-id"):
                gid = int(a["data-group-id"])
                parents = self.current_groups()
                self.group_parent[gid] = parents[-1] if parents else None
                self.pending_group_name = gid
            elif "layer-group-header" in cls.split():
                pass
            self.div_stack.append(gid)
        elif tag == "span" and self.pending_group_name is not None and not cls:
            self.in_header_span = True
        elif tag == "input" and "data-layer-checkbox" in cls.split():
            lid = int(a["data-layer-id"])
            style = a.get("data-layer-style")
            try:
                style = json.loads(style) if style else None
            except json.JSONDecodeError:
                style = None
            if isinstance(style, dict) and isinstance(style.get("symbol"), dict):
                style["symbol"].pop("imageData", None)  # drop base64 PNGs
            groups = self.current_groups()
            self.layers[lid] = {
                "id": lid,
                "name": a.get("data-layer-name"),
                "title": a.get("data-layer-display-name"),
                "wms_path": a.get("data-layer-url"),
                "type": a.get("data-layer-type"),
                "starting_opacity": float(a.get("data-layer-starting-opacity") or 1),
                "group_ids": groups,
                "style": style,
            }
        elif tag == "button" and a.get("data-action") == "description" and a.get("data-layer-id"):
            self.descriptions[int(a["data-layer-id"])] = a.get("data-description") or ""

    def handle_endtag(self, tag):
        if tag == "div" and self.div_stack:
            self.div_stack.pop()
        elif tag == "span" and self.in_header_span:
            self.in_header_span = False

    def handle_data(self, data):
        if self.in_header_span and self.pending_group_name is not None and data.strip():
            self.group_names[self.pending_group_name] = data.strip()
            self.pending_group_name = None
            self.in_header_span = False


def downloadable_ids(root_ids: list[int]) -> set[int]:
    ids: set[int] = set()
    for gid in root_ids:
        page = get(f"/data/x?group_id={gid}")
        for raw in re.findall(r"data-layer='([^']*)'|data-layer=\"([^\"]*)\"", page):
            txt = html.unescape(raw[0] or raw[1])
            try:
                ids.add(int(json.loads(txt)["id"]))
            except (ValueError, KeyError, TypeError):
                continue
    return ids


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("-o", "--out", default="docs/catalog/layers.json")
    ap.add_argument("--explore-html", help="use a saved /explore/ page instead of fetching")
    args = ap.parse_args()

    explore = open(args.explore_html, encoding="utf-8").read() if args.explore_html else get("/explore/")
    p = ExploreParser()
    p.feed(explore)

    ogc = {l["name"]: l for l in json.loads(get("/ogc/layers"))["layers"]}

    roots = sorted(g for g, parent in p.group_parent.items() if parent is None and g in p.group_names)
    dl = downloadable_ids(roots)

    layers = []
    for lid, l in sorted(p.layers.items()):
        geom = (ogc.get(l["name"]) or {}).get("geometry") or {}
        desc_html = p.descriptions.get(lid, "")
        path = [p.group_names.get(g, str(g)) for g in l["group_ids"]]
        layers.append({
            **{k: v for k, v in l.items() if k != "group_ids"},
            "group_ids": l["group_ids"],
            "group_path": path,
            "category": path[0] if path else None,
            "geometry_type": geom.get("geom_type"),
            "srid": geom.get("srid"),
            "unique_column": geom.get("unique_column"),
            "in_ogc_catalog": l["name"] in ogc,
            "downloadable": lid in dl,
            "description_text": strip_html(desc_html),
            "source_links": sorted(set(re.findall(r"https?://[^\s\"'<>)]+", html.unescape(desc_html)))),
        })

    ui_names = {l["name"] for l in layers}
    hidden = sorted(n for n in ogc if n not in ui_names)
    out = {
        "source": BASE,
        "note": "Metadata only. Data are subject to the EnviroData-NM Terms (" + BASE + "/terms).",
        "counts": {
            "ui_layers": len(layers),
            "groups": len(p.group_names),
            "root_groups": len(roots),
            "ogc_tables": len(ogc),
            "downloadable": sum(l["downloadable"] for l in layers),
        },
        "root_groups": [{"id": g, "name": p.group_names[g]} for g in roots],
        "groups": [{"id": g, "name": n, "parent_id": p.group_parent.get(g)} for g, n in sorted(p.group_names.items())],
        "hidden_ogc_tables": hidden,
        "download_blocked_ids": sorted(l["id"] for l in layers if not l["downloadable"]),
        "layers": layers,
    }
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=1, ensure_ascii=False)
    print(json.dumps(out["counts"]), file=sys.stderr)
    print("blocked:", out["download_blocked_ids"], file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
