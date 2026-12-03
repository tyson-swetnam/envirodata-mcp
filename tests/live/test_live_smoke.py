"""Opt-in live smoke tests against the real site (public GETs + read-only POSTs only).

Run with ``ENVIRODATA_LIVE=1 pytest -m live tests/live``. All tests in this module share ONE
server (one HTTP client, one catalog build and one field cache, on one module-scoped event loop),
so a full run makes about 40 public requests at 1 req/s: the 9-GET catalog build once, then
about 30 tool requests. These tests never save response bodies; they assert on shapes only.
"""

from __future__ import annotations

import os

import pytest
import pytest_asyncio

from envirodata_mcp.config import load_settings
from envirodata_mcp.server import build_server, build_state

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(os.environ.get("ENVIRODATA_LIVE") != "1", reason="set ENVIRODATA_LIVE=1 to run"),
    pytest.mark.asyncio(loop_scope="module"),
]

LAYER = "air_facilities_major_title_v"


async def _ok(c, name, args):
    res = await c.call_tool(name, args)
    assert not res.is_error, res.content[0].text[:300]
    out = res.structured_content
    assert out["meta"]["retrieved_at"]
    return out


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def server():
    """One server for the whole module, so the catalog is built once (politeness to the site).

    The fixture yields the server, not an MCP ``Client``: each test opens its own client inside its
    own task (an async-generator fixture would exit the SDK's anyio cancel scope from a different
    task). With an explicit state the server has no lifespan, so the HTTP client is closed here.
    """
    settings = load_settings()
    state = build_state(settings)
    try:
        yield build_server(settings, state=state)
    finally:
        if state.session is not None:  # credentials configured: never logged in here, so no logout
            await state.session.aclose()
        await state.client.aclose()


async def test_public_smoke(server):
    from mcp import Client

    async with Client(server) as c:
        await _public_smoke(c)


async def _public_smoke(c):
    out = await _ok(c, "search_layers", {"query": "title v", "limit": 3})  # catalog build (once): 9 GETs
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


async def test_multipart_aoi_smoke(server):
    """Two far-apart boxes over Lea and Eddy counties: per-part paging and an exact union count.

    About 6 attribute GETs after the shared catalog build (2 parts x (page + ids_only) + 1 cursor page).
    """
    from mcp import Client

    lea = [[-103.6, 32.6], [-103.1, 32.6], [-103.1, 33.0], [-103.6, 33.0], [-103.6, 32.6]]
    eddy = [[-104.5, 32.2], [-104.1, 32.2], [-104.1, 32.5], [-104.5, 32.5], [-104.5, 32.2]]
    aoi = {"type": "geojson", "geometry": {"type": "MultiPolygon", "coordinates": [[lea], [eddy]]}}
    async with Client(server) as c:
        q = await _ok(c, "query_features", {"layer": LAYER, "aoi": aoi, "limit": 2})
        assert q["aoi"]["method"] == "per_part" and len(q["total_count_by_part"]) == 2
        assert q["count_exactness"] == "exact"
        assert q["total_count"] <= q["total_count_upper_bound"]
        assert all("aoi_part" in r for r in q["rows"])
        if q["next_cursor"]:
            q2 = await _ok(c, "query_features", {"layer": LAYER, "aoi": aoi, "limit": 2, "cursor": q["next_cursor"]})
            assert q2["total_count_by_part"] == q["total_count_by_part"]


async def test_geometry_smoke(server):
    """query_features geometry modes on a point layer and a polygon layer (eval addendum #11).

    About 6 requests after the shared catalog build: (page + POST /ogc/geometry) x 3.
    """
    from mcp import Client

    async with Client(server) as c:
        s = await _ok(c, "query_features", {"layer": LAYER, "limit": 2, "geometry": "summary"})
        assert s["geometry_mode"] == "summary"
        for r in s["rows"]:
            gs = r["geometry_summary"]
            assert gs is None or (gs["vertex_count"] >= 1 and gs["area_km2"] is None and len(gs["bbox"]) == 4)
        f = await _ok(c, "query_features", {"layer": LAYER, "limit": 2, "geometry": "full"})
        assert f["geometry_mode"] == "full" and f["features"]["type"] == "FeatureCollection"
        p = await _ok(c, "query_features", {"layer": "nm_counties_counties", "limit": 2, "geometry": "summary"})
        assert all(r["geometry_summary"] is None or r["geometry_summary"]["area_km2"] > 0 for r in p["rows"])


async def test_render_map_smoke(server):
    """One small non-square GetMap plus one GetLegendGraphic (design §12 M1b check 12): 2 GETs
    after the shared catalog build. Asserts on sizes and statuses only; the image is not kept."""
    import base64
    import io

    from mcp import Client
    from PIL import Image

    aoi = {"type": "bbox", "bbox": [-104.0, 32.5, -103.0, 33.0]}
    async with Client(server) as c:
        res = await c.call_tool("render_map", {"layers": [LAYER], "aoi": aoi, "width": 256,
                                               "include_server_legend": True})
        assert not res.is_error, res.content[0].text[:300]
        out = res.structured_content
        imgs = [b for b in res.content if b.type == "image"]
        assert len(imgs) == 2 and out["width"] == 256 and out["height"] != 256
        with Image.open(io.BytesIO(base64.b64decode(imgs[0].data))) as im:
            assert im.size == (out["width"], out["height"])
        assert out["legends"][0]["image_index"] == 1
