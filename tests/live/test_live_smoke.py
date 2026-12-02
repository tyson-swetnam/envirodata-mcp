"""Opt-in live smoke tests against the real site (public GETs + read-only POSTs only).

Run with ``ENVIRODATA_LIVE=1 pytest -m live tests/live``. About 12 requests at 1 req/s.
These tests never save response bodies; they assert on shapes only.
"""

from __future__ import annotations

import os

import pytest

from envirodata_mcp.config import load_settings
from envirodata_mcp.server import build_server

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(os.environ.get("ENVIRODATA_LIVE") != "1", reason="set ENVIRODATA_LIVE=1 to run"),
]

LAYER = "air_facilities_major_title_v"


async def _ok(c, name, args):
    res = await c.call_tool(name, args)
    assert not res.is_error, res.content[0].text[:300]
    out = res.structured_content
    assert out["meta"]["retrieved_at"]
    return out


async def test_public_smoke():
    # The client context lives inside the test task (an async-generator fixture would exit the
    # SDK's anyio cancel scope from a different task).
    from mcp import Client

    async with Client(build_server(load_settings())) as c:
        await _public_smoke(c)


async def _public_smoke(c):
    out = await _ok(c, "search_layers", {"query": "title v", "limit": 3})  # catalog build: 9 GETs
    assert out["results"] and out["meta"]["catalog_version"]
    info = await _ok(c, "get_layer_info", {"layer": LAYER})
    assert info["feature_count"] and info["fields"]
    q = await _ok(c, "query_features", {"layer": LAYER, "limit": 2,
                                        "filters": [{"field": "county", "operator": "equals", "value": "Lea"}]})
    assert q["total_count"] and q["total_count"] < info["feature_count"]
    v = await _ok(c, "get_field_values", {"layer": LAYER, "field": "county", "limit": 5})
    assert v["values"]
    idp = await _ok(c, "identify_point", {"lon": -106.65, "lat": 35.08, "layers": ["nm_counties_counties"]})
    assert idp["results"] or idp["no_hits"]
    s = await _ok(c, "summarize_area", {"aoi": {"type": "point", "lon": -103.2, "lat": 32.7, "buffer_ft": 5280},
                                         "layers": [LAYER, "nm_counties_counties"], "rows_per_layer": 1})
    assert s["caveat"] and len(s["layers"]) + len(s["zero_count_layers"]) >= 1
    g = await _ok(c, "geocode_place", {"query": "Albuquerque", "limit": 3})
    assert g["results"]
    d = await _ok(c, "download_layer", {"layer": LAYER})
    assert d["url"].startswith("https://envirodata-nm.unm.edu/data/download/layer/")
    res = await c.call_tool("query_features", {"layer": "no_such_table_xyz"})
    assert res.is_error
    res = await c.call_tool("download_layer", {"layer": 332})
    assert res.is_error and res.structured_content["error"]["code"] == "download_blocked"
