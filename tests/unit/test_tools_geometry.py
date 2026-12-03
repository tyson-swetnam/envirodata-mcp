"""query_features(geometry=...) through the MCP layer (design §9.1 "Geometry modes", "Geometry fails
closed", §10.1). Upstream is respx-mocked; no network. All coordinates and rows are synthetic."""

from __future__ import annotations

import json
import math
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from mcp import Client

from envirodata_mcp.config import load_settings
from envirodata_mcp.geo.features import FULL_VERTEX_BUDGET, count_vertices
from envirodata_mcp.safety.budget import serialize
from envirodata_mcp.server import build_server
from envirodata_mcp.tools.geometry import FALLBACK_WARNING, NO_ID_WARNING, full_geometry_chars, full_vertex_budget
from envirodata_mcp.tools.parts import SKIPPED_ROW_WARNING, decode_cursor
from envirodata_mcp.tools.public import finalize_query
from tests.conftest import ORIGIN, attr_payload, make_state, row

ATTR17 = f"{ORIGIN}/ogc/attributes/syn_air_sites"
GEOM17 = f"{ORIGIN}/ogc/geometry/syn_air_sites"
ATTR281 = f"{ORIGIN}/ogc/attributes/syn_huc_basins"
GEOM281 = f"{ORIGIN}/ogc/geometry/syn_huc_basins"
FORMAT_MSG = "geometry format not as expected"


def sq(x0, y0, d=0.1):
    return [[x0, y0], [x0 + d, y0], [x0 + d, y0 + d], [x0, y0 + d], [x0, y0]]


def circle(lon0, lat0, r, n):
    ring = [[lon0 + r * math.cos(2 * math.pi * i / n), lat0 + r * math.sin(2 * math.pi * i / n)] for i in range(n)]
    return [*ring, ring[0]]


def point(i):
    return {"type": "Point", "coordinates": [round(-106.6 + i * 0.0012345, 7), round(35.0 + i * 0.0006789, 7)]}


def basin(i):
    return {"type": "MultiPolygon", "coordinates": [[sq(-107.0 + i * 0.2, 34.0)]]}


class GeometryUpstream:
    """A synthetic POST /ogc/geometry/{table}: answers {"features":[{id, geometry}]} for the asked ids."""

    def __init__(self, geom_of, skip=()):
        self.geom_of = geom_of
        self.skip = set(skip)
        self.bodies: list[dict] = []

    def __call__(self, request):
        body = json.loads(request.content)
        self.bodies.append(body)
        feats = [{"id": i, "geometry": self.geom_of(i)} for i in body["ids"] if i not in self.skip]
        return httpx.Response(200, json={"synthetic": True, "features": feats})


@pytest.fixture
def srv(settings, router):
    return build_server(settings, state=make_state(settings, router))


async def call(server, args):
    async with Client(server) as c:
        res = await c.call_tool("query_features", args)
    assert res.structured_content is not None
    return res.structured_content, res.is_error


def data_paths(router):
    return [c.request.url.path for c in router.calls
            if c.request.url.path not in ("/", "/explore/", "/ogc/layers", "/data/x")]


# ---- summary ------------------------------------------------------------------------------------------
async def test_summary_point_layer(srv, router):
    router.get(ATTR17).mock(return_value=httpx.Response(200, json=attr_payload([row(1), row(2), row(3)], total=3)))
    up = GeometryUpstream(point)
    groute = router.post(GEOM17).mock(side_effect=up)
    out, err = await call(srv, {"layer": 17, "geometry": "summary", "limit": 10})
    assert not err, out
    assert groute.call_count == 1 and up.bodies == [{"ids": [1, 2, 3]}]
    assert out["geometry_mode"] == "summary" and out["features"] is None
    gs = out["rows"][0]["geometry_summary"]
    assert gs["vertex_count"] == 1 and gs["area_km2"] is None and len(gs["bbox"]) == 4
    assert gs["bbox"][0] <= point(1)["coordinates"][0] <= gs["bbox"][2]
    assert out["rows"][0]["site_name"] == "Fake Site 1"  # the projected row is kept
    info = out["geometry_info"]
    assert info["requested"] == info["returned"] == "summary" and info["missing"] == 0 and info["vertex_count"] == 3
    assert out["meta"]["requests"] == 2
    assert {p["endpoint"] for p in out["meta"]["provenance"]} == {"/ogc/attributes/{table}",
                                                                  "/ogc/geometry/{table}"}


async def test_summary_polygon_layer_has_geodesic_area(srv, router):
    rows = [row(10), row(11)]
    router.get(ATTR281).mock(return_value=httpx.Response(200, json=attr_payload(rows, total=2)))
    router.post(GEOM281).mock(side_effect=GeometryUpstream(basin))
    out, err = await call(srv, {"layer": 281, "geometry": "summary"})
    assert not err, out
    for r in out["rows"]:
        gs = r["geometry_summary"]
        assert 85 < gs["area_km2"] < 115 and gs["vertex_count"] == 5  # 0.1 deg square near 34N
    assert out["rows"][0]["geometry_summary"]["bbox"] == [-105.0, 34.0, -104.9, 34.1]


async def test_id_mismatch_gives_null_geometry_and_warning(srv, router):
    router.get(ATTR17).mock(return_value=httpx.Response(200, json=attr_payload([row(1), row(2), row(3)], total=3)))
    router.post(GEOM17).mock(side_effect=GeometryUpstream(point, skip={2}))
    out, err = await call(srv, {"layer": 17, "geometry": "summary"})
    assert not err
    assert [r["geometry_summary"] is None for r in out["rows"]] == [False, True, False]
    assert out["geometry_info"]["missing"] == 1
    assert any("1 of 3 rows have no geometry" in w for w in out["meta"]["warnings"])

    out, err = await call(srv, {"layer": 17, "geometry": "full"})
    assert not err
    feats = out["features"]["features"]
    assert [f["geometry"] is None for f in feats] == [False, True, False]
    assert [f["id"] for f in feats] == [1, 2, 3]


async def test_rows_without_id_column_skip_the_geometry_request(srv, router):
    cols = ["site_name", "county"]
    payload = attr_payload([{"Site Name": "Fake A", "County": "Testa"}], total=1, columns=cols,
                           display=["Site Name", "County"])
    router.get(ATTR17).mock(return_value=httpx.Response(200, json=payload))
    groute = router.post(GEOM17).mock(return_value=httpx.Response(500))
    out, err = await call(srv, {"layer": 17, "geometry": "summary"})
    assert not err, out
    assert groute.call_count == 0 and out["rows"][0]["geometry_summary"] is None
    assert NO_ID_WARNING in out["meta"]["warnings"]


# ---- full -----------------------------------------------------------------------------------------------
async def test_full_point_layer_feature_collection(srv, router):
    router.get(ATTR17).mock(return_value=httpx.Response(200, json=attr_payload([row(1), row(2)], total=7)))
    router.post(GEOM17).mock(side_effect=GeometryUpstream(point))
    out, err = await call(srv, {"layer": 17, "geometry": "full", "fields": ["county"], "limit": 2})
    assert not err, out
    assert out["geometry_mode"] == "full" and out["rows"] == []
    fc = out["features"]
    assert fc["type"] == "FeatureCollection" and len(fc["features"]) == 2
    f = fc["features"][0]
    assert f["type"] == "Feature" and f["id"] == 1
    assert f["properties"] == {"id": 1, "county": "Testa"}  # same projection as rows
    x, y = f["geometry"]["coordinates"]
    assert (x, y) == (round(point(1)["coordinates"][0], 5), round(point(1)["coordinates"][1], 5))
    info = out["geometry_info"]
    assert info["returned"] == "full" and not info["simplified"] and info["decimals"] == 5
    assert info["vertex_budget"] == full_vertex_budget(20_000) and info["vertex_count"] == 2
    assert out["returned_count"] == 2 and out["next_offset"] == 2


async def test_full_polygon_layer_simplified_to_budget(srv, router):
    rows = [row(1), row(2)]
    router.get(ATTR281).mock(return_value=httpx.Response(200, json=attr_payload(rows, total=2)))
    big = {1: circle(-106.0, 35.0, 0.05, 3500), 2: circle(-105.0, 35.5, 0.04, 3500)}
    router.post(GEOM281).mock(side_effect=GeometryUpstream(
        lambda i: {"type": "MultiPolygon", "coordinates": [[big[i]]]}))
    out, err = await call(srv, {"layer": 281, "geometry": "full"})
    assert not err, out
    info = out["geometry_info"]
    assert out["geometry_mode"] == "full" and info["simplified"] is True and info["tolerance_m"] >= 1
    assert info["vertex_count"] <= FULL_VERTEX_BUDGET
    feats = out["features"]["features"]
    assert sum(count_vertices(f["geometry"]) for f in feats) == info["vertex_count"]
    assert all(f["geometry"]["type"] == "MultiPolygon" for f in feats)


async def test_full_falls_back_to_summary_when_it_cannot_fit(srv, router):
    router.get(ATTR17).mock(return_value=httpx.Response(200, json=attr_payload([row(1), row(2)], total=2)))
    pts = {i: [[-106.0 + k * 1e-4, 35.0 + i * 0.01] for k in range(3000)] for i in (1, 2)}
    router.post(GEOM17).mock(side_effect=GeometryUpstream(lambda i: {"type": "MultiPoint", "coordinates": pts[i]}))
    out, err = await call(srv, {"layer": 17, "geometry": "full"})
    assert not err, out
    assert out["geometry_mode"] == "summary" and out["features"] is None
    assert out["rows"][0]["geometry_summary"]["vertex_count"] == 3000
    assert out["geometry_info"]["requested"] == "full" and out["geometry_info"]["returned"] == "summary"
    assert FALLBACK_WARNING.format(budget=FULL_VERTEX_BUDGET) in out["meta"]["warnings"]
    assert "download_layer" in FALLBACK_WARNING


async def test_count_only_makes_no_geometry_request(srv, router):
    router.get(ATTR17).mock(return_value=httpx.Response(200, json=attr_payload([row(1)], total=40)))
    groute = router.post(GEOM17).mock(return_value=httpx.Response(500))
    out, err = await call(srv, {"layer": 17, "geometry": "full", "limit": 0})
    assert not err, out
    assert groute.call_count == 0 and out["total_count"] == 40
    assert out["features"] == {"type": "FeatureCollection", "features": []} and out["returned_count"] == 0


# ---- fail closed ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("geom", [
    {"type": "Point", "coordinates": [-11_871_000.0, 4_163_000.0]},  # looks like EPSG:3857
    "POINT(-106.65 35.08)",  # WKT
    {"coordinates": [-106.65, 35.08]},  # no type
    {"type": "Point", "coordinates": [35.08, -106.65]},  # lat,lon
])
async def test_geometry_fails_closed(srv, router, geom):
    router.get(ATTR17).mock(return_value=httpx.Response(200, json=attr_payload([row(1), row(2)], total=2)))
    router.post(GEOM17).mock(side_effect=GeometryUpstream(lambda i: point(i) if i == 1 else geom))
    for mode in ("summary", "full"):
        out, err = await call(srv, {"layer": 17, "geometry": mode})
        assert err and out["error"]["code"] == "upstream_error" and out["error"]["message"] == FORMAT_MSG


@pytest.mark.parametrize("body", [
    b'{"features":[{"id":1,"geometry":{"type":"Point","coordinates":[NaN,35.0]}}]}',
    b'{"features":[{"id":1,"geometry":{"type":"Point","coordinates":[-106.6,Infinity]}}]}',
    b'{"features":[{"id":1,"geometry":"0101000020E6100000"}]}',
    b'{"geometries":[]}',
])
async def test_geometry_fails_closed_raw_bodies(srv, router, body):
    router.get(ATTR17).mock(return_value=httpx.Response(200, json=attr_payload([row(1)], total=1)))
    router.post(GEOM17).mock(return_value=httpx.Response(200, content=body,
                                                         headers={"content-type": "application/json"}))
    out, err = await call(srv, {"layer": 17, "geometry": "summary"})
    assert err and out["error"]["code"] == "upstream_error" and out["error"]["message"] == FORMAT_MSG


# ---- request budget ----------------------------------------------------------------------------------------
async def test_estimate_counts_geometry_batches(env, router):
    s = load_settings({**env, "ENVIRODATA_MAX_REQUESTS_PER_CALL": "1"})
    server = build_server(s, state=make_state(s, router))
    route = router.get(ATTR17).mock(return_value=httpx.Response(200, json=attr_payload([row(1)], total=1)))
    router.post(GEOM17).mock(side_effect=GeometryUpstream(point))
    out, err = await call(server, {"layer": 17, "geometry": "summary"})
    assert err and out["error"]["code"] == "too_large" and out["error"]["details"]["estimated_requests"] == 2
    assert data_paths(router) == []  # refused before any data request
    out, err = await call(server, {"layer": 17})
    assert not err and route.call_count == 1


# ---- result-size budget --------------------------------------------------------------------------------------
async def test_result_budget_cuts_features(env, router):
    s = load_settings({**env, "ENVIRODATA_MAX_RESULT_CHARS": "8000"})
    server = build_server(s, state=make_state(s, router))
    rows = [row(i, **{"Site Name": "N" * 300}) for i in range(1, 41)]
    router.get(ATTR17).mock(return_value=httpx.Response(200, json=attr_payload(rows, total=500)))
    router.post(GEOM17).mock(side_effect=GeometryUpstream(point))
    async with Client(server) as c:
        res = await c.call_tool("query_features", {"layer": 17, "geometry": "full", "limit": 40})
    out = res.structured_content
    assert not res.is_error, out
    assert len(serialize(out)) + len(res.content[0].text) <= 8000
    feats = out["features"]["features"]
    assert out["truncated"] is True and 0 < len(feats) < 40
    assert out["returned_count"] == len(feats) and out["next_offset"] == len(feats)
    assert "…[truncated" in feats[0]["properties"]["site_name"]  # cells in properties are cut first
    assert out["geometry_info"]["vertex_count"] == len(feats)
    assert out["rows"] == []


def test_finalize_recomputes_cursor_from_features():
    """A per-part full page cut by the result budget resumes after the last kept feature."""
    from envirodata_mcp.tools.parts import encode_cursor

    def feat(i, part):
        return {"type": "Feature", "id": i, "properties": {"id": i, "aoi_part": part},
                "geometry": {"type": "Point", "coordinates": [-106.6, 35.0]}}

    data = {"total_count_by_part": [3, 5], "cursor": encode_cursor(0, 1, "q" * 16), "rows": [],
            "geometry_mode": "full", "geometry_info": {"vertex_count": 9},
            "features": {"type": "FeatureCollection", "features": [feat(2, 0), feat(3, 0), feat(10, 1)]}}
    finalize_query(data)
    assert data["returned_count"] == 3 and data["geometry_info"]["vertex_count"] == 3
    assert decode_cursor(data["next_cursor"])[:2] == (1, 1)
    data["features"]["features"].pop()
    finalize_query(data)
    assert data["returned_count"] == 2 and decode_cursor(data["next_cursor"])[:2] == (1, 0)


# ---- multi-part AOIs (track 1 pages) --------------------------------------------------------------------------
WEST, EAST = sq(-106.7, 35.0), sq(-105.0, 36.0)
MULTI = {"type": "geojson", "geometry": {"type": "MultiPolygon", "coordinates": [[WEST], [EAST]]}}


def per_part_attr(rows_by_side):
    def handler(request):
        qs = {k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()}
        side = "west" if json.loads(qs["aoi_coordinates"])[0][0] < -105.5 else "east"
        rows = rows_by_side[side]
        if qs.get("ids_only") == "1":
            return httpx.Response(200, json={"synthetic": True, "ids": [r["id"] for r in rows], "row_keys": ["id"],
                                             "returned_count": len(rows), "truncated": False})
        off, lim = int(qs["offset"]), int(qs["limit"])
        return httpx.Response(200, json=attr_payload(rows[off:off + lim], total=len(rows)))
    return handler


@pytest.mark.parametrize("mode", ["summary", "full"])
async def test_multipart_page_with_geometry(srv, router, mode):
    router.get(ATTR17).mock(side_effect=per_part_attr({"west": [row(1), row(2)], "east": [row(3), row(2)]}))
    up = GeometryUpstream(point)
    router.post(GEOM17).mock(side_effect=up)
    out, err = await call(srv, {"layer": 17, "aoi": MULTI, "geometry": mode, "limit": 10})
    assert not err, out
    assert out["aoi"]["method"] == "per_part" and out["total_count"] == 3
    assert len(up.bodies) == 1 and sorted(up.bodies[0]["ids"]) == [1, 2, 3]  # deduplicated page ids
    items = out["rows"] if mode == "summary" else [f["properties"] for f in out["features"]["features"]]
    assert sorted(r["id"] for r in items) == [1, 2, 3]
    assert all(isinstance(r["aoi_part"], int) for r in items)
    if mode == "summary":
        assert all(r["geometry_summary"]["vertex_count"] == 1 for r in items)
    else:
        assert all(f["geometry"]["type"] == "Point" for f in out["features"]["features"])
    assert out["returned_count"] == 3 and out["next_cursor"] is None


async def test_multipart_estimate_includes_geometry(env, router):
    s = load_settings({**env, "ENVIRODATA_MAX_REQUESTS_PER_CALL": "4"})  # 2 parts x 2 = 4, + 1 geometry
    server = build_server(s, state=make_state(s, router))
    router.get(ATTR17).mock(side_effect=per_part_attr({"west": [row(1)], "east": [row(3)]}))
    router.post(GEOM17).mock(side_effect=GeometryUpstream(point))
    out, err = await call(server, {"layer": 17, "aoi": MULTI, "geometry": "summary"})
    assert err and out["error"]["code"] == "too_large" and out["error"]["details"]["estimated_requests"] == 5
    out, err = await call(server, {"layer": 17, "aoi": MULTI})
    assert not err, out


# ---- full geometry vs the result size budget (no empty pages, no stalled paging) ---------------------------
def big_basin(i):
    return {"type": "MultiPolygon", "coordinates": [[circle(-106.0 + i * 0.01, 35.0, 0.05, 800)]]}


@pytest.mark.parametrize("chars", [20_000, 60_000])
async def test_full_detailed_polygon_fits_the_result_budget(env, router, chars):
    """One 800-vertex polygon used to be dropped whole by the result-size cut (next_offset == offset)."""
    s = load_settings({**env, "ENVIRODATA_MAX_RESULT_CHARS": str(chars)})
    server = build_server(s, state=make_state(s, router))
    router.get(ATTR281).mock(return_value=httpx.Response(200, json=attr_payload([row(4)], total=10)))
    router.post(GEOM281).mock(side_effect=GeometryUpstream(big_basin))
    async with Client(server) as c:
        res = await c.call_tool("query_features", {"layer": 281, "geometry": "full", "limit": 1, "offset": 3})
    out = res.structured_content
    assert not res.is_error, out
    assert len(serialize(out)) + len(res.content[0].text) <= chars
    assert out["geometry_mode"] == "full" and len(out["features"]["features"]) == 1
    assert out["returned_count"] == 1 and out["next_offset"] == 4
    info = out["geometry_info"]
    assert 0 < info["vertex_count"] <= info["vertex_budget"] <= full_vertex_budget(chars) <= FULL_VERTEX_BUDGET
    assert info["simplified"] is (info["vertex_count"] < 801)  # 1,201 vertices fit at 60,000 chars
    assert len(serialize(out["features"]["features"][0]["geometry"])) <= full_geometry_chars(chars)


async def test_full_at_the_smallest_result_budget_never_stalls(env, router):
    """At 5,000 chars nothing but meta and the envelope fits: summaries, and paging still advances."""
    s = load_settings({**env, "ENVIRODATA_MAX_RESULT_CHARS": "5000"})
    server = build_server(s, state=make_state(s, router))
    router.get(ATTR281).mock(return_value=httpx.Response(200, json=attr_payload([row(4)], total=10)))
    router.post(GEOM281).mock(side_effect=GeometryUpstream(big_basin))
    out, err = await call(server, {"layer": 281, "geometry": "full", "limit": 1, "offset": 3})
    assert not err, out
    assert out["geometry_mode"] == "summary" and out["next_offset"] == 4


async def test_full_detailed_polygons_per_part_cursor_advances(srv, router):
    router.get(ATTR281).mock(side_effect=per_part_attr({"west": [row(1), row(2)], "east": [row(3)]}))
    router.post(GEOM281).mock(side_effect=GeometryUpstream(big_basin))
    out, err = await call(srv, {"layer": 281, "aoi": MULTI, "geometry": "full", "limit": 1})
    assert not err, out
    assert out["returned_count"] == 1 and len(out["features"]["features"]) == 1
    assert out["next_cursor"] != out["cursor"] and decode_cursor(out["next_cursor"])[:2] == (0, 1)


def test_finalize_never_repeats_the_offset_when_a_page_is_emptied():
    data = {"total_count": 10, "offset": 3, "next_offset": 4, "returned_count": 1, "rows": [],
            "geometry_mode": "full", "geometry_info": {"vertex_count": 800},
            "features": {"type": "FeatureCollection", "features": []}, "meta": {"warnings": []}}
    finalize_query(data)
    assert data["returned_count"] == 0 and data["next_offset"] == 4  # the oversized row is skipped
    assert data["meta"]["warnings"] == [SKIPPED_ROW_WARNING] and data["geometry_info"]["vertex_count"] == 0
    finalize_query(data)  # a later pass with nothing left to cut changes nothing
    assert data["next_offset"] == 4 and data["meta"]["warnings"] == [SKIPPED_ROW_WARNING]
    end = {"total_count": 4, "offset": 3, "next_offset": None, "returned_count": 1, "rows": [], "meta": {}}
    finalize_query(end)
    assert end["next_offset"] is None and end["meta"]["warnings"] == [SKIPPED_ROW_WARNING]


async def test_full_single_feature_larger_than_the_result_budget_falls_back(srv, router):
    """400 points cannot be simplified and alone exceed the page's geometry characters: summaries."""
    pts = [[-106.0 + k * 1e-4, 35.0] for k in range(400)]
    router.get(ATTR17).mock(return_value=httpx.Response(200, json=attr_payload([row(1)], total=3)))
    router.post(GEOM17).mock(side_effect=GeometryUpstream(lambda i: {"type": "MultiPoint", "coordinates": pts}))
    out, err = await call(srv, {"layer": 17, "geometry": "full", "limit": 1})
    assert not err, out
    assert out["geometry_mode"] == "summary" and out["rows"][0]["geometry_summary"]["vertex_count"] == 400
    assert any(w.startswith("full geometry does not fit") for w in out["meta"]["warnings"])
    assert out["returned_count"] == 1 and out["next_offset"] == 1
