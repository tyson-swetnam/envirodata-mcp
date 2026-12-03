"""Geometry parsing, summaries and the full-mode vertex budget (geo/features.py; design §9.1)."""

from __future__ import annotations

import math

import pytest
import shapely
from shapely.geometry import Polygon, shape

from envirodata_mcp.client.errors import EnviroDataError
from envirodata_mcp.geo import features as F
from envirodata_mcp.geo.aoi import geodesic_area_km2
from envirodata_mcp.geo.buffer import local_transformers, to_local


def circle(lon0: float, lat0: float, radius_deg: float, n: int) -> list[list[float]]:
    ring = [[lon0 + radius_deg * math.cos(2 * math.pi * i / n), lat0 + radius_deg * math.sin(2 * math.pi * i / n)]
            for i in range(n)]
    return [*ring, ring[0]]


SQUARE = [[-106.7, 35.0], [-106.6, 35.0], [-106.6, 35.1], [-106.7, 35.1], [-106.7, 35.0]]
POINT = {"type": "Point", "coordinates": [-106.6501234, 35.0844567]}
MPOLY = {"type": "MultiPolygon", "coordinates": [[SQUARE]]}


# ---- batching and ids ---------------------------------------------------------------------------
def test_batches_split_at_1000():
    ids = list(range(2500))
    out = F.batches(ids)
    assert [len(b) for b in out] == [1000, 1000, 500]
    assert [i for b in out for i in b] == ids
    assert F.batches([]) == []
    assert F.batches([1, 2, 3], size=2) == [[1, 2], [3]]
    with pytest.raises(ValueError):
        F.batches([1], size=0)
    assert [F.batch_count(n) for n in (0, 1, 100, 1000, 1001)] == [0, 1, 1, 1, 2]


def test_id_key_matches_ints_and_digit_strings():
    assert F.id_key(16) == F.id_key("16") == 16
    assert F.id_key(True) is None and F.id_key(None) is None and F.id_key(1.5) is None
    assert F.id_key("abc") == "abc"
    assert F.id_key("x" * 200) is None


# ---- parsing (fail closed) -------------------------------------------------------------------------
def test_parse_valid_geometries():
    p = F.parse_geometry(POINT)
    assert p.type == "Point" and p.vertex_count == 1 and not p.polygonal
    m = F.parse_geometry(MPOLY)
    assert m.vertex_count == 5 and m.polygonal and m.bbox == (-106.7, 35.0, -106.6, 35.1)
    z = F.parse_geometry({"type": "LineString", "coordinates": [[-106.7, 35.0, 1500], [-106.6, 35.1, 1600]]})
    assert z.coordinates == [[-106.7, 35.0], [-106.6, 35.1]]  # altitude dropped
    empty = F.parse_geometry({"type": "MultiPolygon", "coordinates": []})
    assert empty.vertex_count == 0 and empty.bbox is None
    # A basin that extends into a neighbouring state is still "near New Mexico".
    assert F.parse_geometry({"type": "Polygon", "coordinates": [[[-108, 36], [-104, 36], [-104, 39.5],
                                                                 [-108, 39.5], [-108, 36]]]}).bbox


@pytest.mark.parametrize("geom", [
    {"type": "Point", "coordinates": [-11_871_000.0, 4_163_000.0]},  # EPSG:3857 metres
    {"type": "MultiPolygon", "coordinates": [[[[-11_871_000, 4_163_000], [-11_860_000, 4_163_000],
                                               [-11_860_000, 4_170_000], [-11_871_000, 4_163_000]]]]},
    "POINT(-106.65 35.08)",  # WKT
    "MULTIPOLYGON(((-106.7 35,-106.6 35,-106.6 35.1,-106.7 35)))",
    {"coordinates": [-106.65, 35.08]},  # missing type
    {"type": "GeometryCollection", "geometries": [POINT]},
    {"type": "Point"},  # missing coordinates
    {"type": "Point", "coordinates": [float("nan"), 35.0]},
    {"type": "Point", "coordinates": [-106.65, float("inf")]},
    {"type": "Point", "coordinates": [35.08, -106.65]},  # lat,lon
    {"type": "Point", "coordinates": [106.65, 35.08]},  # lost sign: far from NM
    {"type": "Point", "coordinates": [2.35, 48.85]},  # valid lon/lat, but nowhere near NM
    {"type": "Point", "coordinates": ["-106.65", "35.08"]},
    {"type": "Point", "coordinates": [True, 35.0]},
    {"type": "Point", "coordinates": [-106.65]},
    {"type": "Point", "coordinates": []},
    {"type": "Polygon", "coordinates": SQUARE},  # wrong nesting depth
    {"type": "Polygon", "coordinates": [[[-106.7, 35.0], [-106.6, 35.0], [-106.7, 35.0]]]},  # ring < 4
    {"type": "Polygon", "coordinates": []},
    {"type": "LineString", "coordinates": [[-106.7, 35.0]]},
    {"type": "Feature", "geometry": POINT},  # a Feature is not a geometry object
    None, [], 42,
])
def test_parse_fails_closed(geom):
    with pytest.raises(EnviroDataError) as ei:
        F.parse_geometry(geom)
    assert ei.value.code == "upstream_error"
    assert ei.value.message == "geometry format not as expected"


def test_parse_response_shape_and_ids():
    out: dict = {}
    payload = {"features": [{"id": 1, "geometry": POINT}, {"id": 99, "geometry": POINT},
                            {"id": 2, "geometry": None}, {"id": 1, "geometry": MPOLY}]}
    F.parse_geometry_response(payload, {1, 2, 3}, out, [0])
    assert set(out) == {1, 2}  # 99 was not requested; 3 is missing
    assert out[1].type == "Point"  # the first answer for an id wins
    assert out[2] is None  # explicit null geometry
    for bad in ({"rows": []}, [], "x", {"features": [{"geometry": POINT}]}, {"features": ["x"]},
                {"features": [{"id": True, "geometry": POINT}]}):
        with pytest.raises(EnviroDataError) as ei:
            F.parse_geometry_response(bad, {1}, {}, [0])
        assert ei.value.message == "geometry format not as expected"


def test_vertex_caps_before_shapely(monkeypatch):
    monkeypatch.setattr(F, "MAX_TOTAL_VERTICES", 8)
    total = [0]
    F.parse_geometry(MPOLY, total)
    with pytest.raises(EnviroDataError) as ei:
        F.parse_geometry(MPOLY, total)  # 10 > 8 across the call
    assert ei.value.code == "too_large" and "download_layer" in ei.value.hint

    monkeypatch.setattr(F, "MAX_TOTAL_VERTICES", 1_000_000)
    monkeypatch.setattr(F, "MAX_FEATURE_VERTICES", 3)
    big = F.parse_geometry(MPOLY)
    assert big.oversized and big.coordinates is None and big.vertex_count == 5 and big.bbox
    s = F.summarize(big)
    assert s["area_km2"] is None and s["vertex_count"] == 5 and s["bbox"]
    assert F.fit_full([big]) is None


# ---- summary ----------------------------------------------------------------------------------------
def test_summary_polygon_point_line():
    s = F.summarize(F.parse_geometry(MPOLY))
    expected = geodesic_area_km2(shape(MPOLY))
    assert s["area_km2"] == pytest.approx(expected, abs=1e-3) and 95 < s["area_km2"] < 105
    assert s["vertex_count"] == 5 and s["bbox"] == [-106.7, 35.0, -106.6, 35.1]
    p = F.summarize(F.parse_geometry(POINT))
    assert p["area_km2"] is None and p["vertex_count"] == 1
    assert p["bbox"] == [-106.65013, 35.08445, -106.65012, 35.08446]  # rounded outward
    line = F.summarize(F.parse_geometry({"type": "LineString", "coordinates": SQUARE[:3]}))
    assert line["area_km2"] is None and line["vertex_count"] == 3
    assert F.summarize(F.parse_geometry({"type": "MultiPolygon", "coordinates": []}))["area_km2"] == 0.0


# ---- full mode ----------------------------------------------------------------------------------------
def test_full_under_budget_is_rounded_not_simplified():
    fit = F.fit_full([F.parse_geometry(POINT), None, F.parse_geometry(MPOLY)])
    assert fit is not None and not fit.simplified and fit.tolerance_m is None and fit.vertex_count == 6
    assert fit.geometries[0] == {"type": "Point", "coordinates": [-106.65012, 35.08446]}
    assert fit.geometries[1] is None
    assert fit.geometries[2]["type"] == "MultiPolygon"


def test_full_simplifies_in_metres_until_it_fits():
    ring = circle(-106.0, 35.0, 0.05, 8000)  # ~5 km radius, 8,001 positions
    parsed = F.parse_geometry({"type": "MultiPolygon", "coordinates": [[ring]]})
    fit = F.fit_full([parsed, F.parse_geometry(POINT)])
    assert fit is not None and fit.simplified and fit.tolerance_m in F.TOLERANCES_M
    assert fit.vertex_count <= F.FULL_VERTEX_BUDGET
    out = fit.geometries[0]
    assert out["type"] == "MultiPolygon"
    flat = [v for poly in out["coordinates"] for r in poly for pos in r for v in pos]
    assert all(round(v, 5) == v for v in flat)
    simple = shape(out)
    assert simple.is_valid and F.count_vertices(out) == fit.vertex_count - 1
    # Units: the simplified boundary stays within the tolerance (metres) of the original.
    orig = Polygon(ring)
    fwd, _ = local_transformers(orig)
    d = shapely.hausdorff_distance(to_local(orig.exterior, fwd), to_local(simple.geoms[0].exterior, fwd))
    assert d <= fit.tolerance_m + 2.0  # + rounding to 5 decimals (~1 m)
    # The smallest tolerance that fits is used: one step smaller does not fit.
    idx = F.TOLERANCES_M.index(fit.tolerance_m)
    if idx > 0:
        smaller = F.fit_full([parsed], tolerances=F.TOLERANCES_M[:idx])
        assert smaller is None or smaller.vertex_count > F.FULL_VERTEX_BUDGET - 1


def test_full_cannot_fit_returns_none():
    pts = [[-106.0 + i * 1e-4, 35.0] for i in range(6000)]  # points cannot be simplified
    assert F.fit_full([F.parse_geometry({"type": "MultiPoint", "coordinates": pts})]) is None


def test_count_vertices():
    assert F.count_vertices(MPOLY) == 5 and F.count_vertices(POINT) == 1
    assert F.count_vertices(None) == 0 and F.count_vertices({"type": "Point"}) == 0
