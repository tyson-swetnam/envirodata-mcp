#!/usr/bin/env python3
"""Build a metadata-only layer catalog for EnviroData-NM.

Thin wrapper over ``envirodata_mcp.catalog.builder`` (the parsing and assembly code is
shared with the MCP server). The output keeps the original keys and adds derived fields
(``geometry_class``, ``volatile``, ``inferred_agency``, ``personal_data_note``, group
``layer_ids``, hidden-table metadata and the ``version_token``).

Sources (all public, unauthenticated GETs, ~1 req/s):
  - /                    main.css?v= deploy token (catalog version)
  - /explore/            layer tree: ids, table names, titles, group path, style, description
  - /ogc/layers          PostGIS table catalog: geometry type, srid, unique column
  - /data/x?group_id=N   root group pages: which layers have a download button

Holds metadata only (no feature data), per the site's Terms.

Usage:
  python3 -I scripts/build_catalog.py [-o docs/catalog/layers.json] [--explore-html FILE]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.parse
import urllib.request

try:
    from envirodata_mcp import PRODUCTION_ORIGIN, __version__
    from envirodata_mcp.catalog import builder
except ImportError:  # running from a checkout without the package installed
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
    from envirodata_mcp import PRODUCTION_ORIGIN, __version__
    from envirodata_mcp.catalog import builder

BASE = PRODUCTION_ORIGIN
UA = f"envirodata-mcp-catalog/{__version__} (+metadata only)"
_last = 0.0


def get(path: str, params: dict | None = None) -> str:
    """Throttled (1 req/s) GET on the fixed origin. Redirects are not followed."""
    global _last
    wait = 1.0 - (time.monotonic() - _last)
    if wait > 0:
        time.sleep(wait)
    url = BASE + path + ("?" + urllib.parse.urlencode(params) if params else "")

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):  # noqa: ANN002, ANN003
            return None

    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, headers={"User-Agent": UA})  # noqa: S310 - fixed https origin
    with opener.open(req, timeout=60) as r:
        body = r.read().decode("utf-8", "replace")
    _last = time.monotonic()
    return body


def build(explore_html: str | None = None) -> builder.BuildResult:
    token = builder.parse_version_token(get("/"))
    explore = builder.parse_explore(explore_html if explore_html is not None else get("/explore/"))
    ogc = builder.parse_ogc_layers(json.loads(get("/ogc/layers")))
    dl: set[int] = set()
    for gid in builder.root_group_ids(explore):
        dl |= builder.parse_download_ids(get("/data/x", {"group_id": gid}))
    return builder.assemble_catalog(explore, ogc, dl, token)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("-o", "--out", default="docs/catalog/layers.json")
    ap.add_argument("--explore-html", help="use a saved /explore/ page instead of fetching")
    args = ap.parse_args(argv)

    explore_html = None
    if args.explore_html:
        with open(args.explore_html, encoding="utf-8") as fh:
            explore_html = fh.read()
    res = build(explore_html)
    out = res.catalog
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=1, ensure_ascii=False)
    for w in res.warnings:
        print("warning:", w, file=sys.stderr)
    print(json.dumps(out["counts"]), file=sys.stderr)
    print("blocked:", out["download_blocked_ids"], file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
