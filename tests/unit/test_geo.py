"""Geometry helpers: axis, buffers, union-or-fail, caps, request-line encoding (design §3.4)."""

from __future__ import annotations

import json
import math

import pytest
from pydantic import TypeAdapter
from shapely.geometry import Polygon

from envirodata_mcp.client.errors import EnviroDataError
from envirodata_mcp.client.http import request_line_length
from envirodata_mcp.geo.aoi import AOI, geodesic_area_km2, prepare_aoi, union_or_fail
from envirodata_mcp.geo.axis import looks_swapped, outside_nm_warning, to_wms130_bbox
from envirodata_mcp.geo.buffer import buffer_feet
from envirodata_mcp.geo.encode import (
    REQUEST_LINE_BUDGET,
    encode_for_attributes,
    ring_polygon,
    simplify_superset,
    validate_ring,
)

AOI_ADAPTER = TypeAdapter(AOI)
BIG = 1e9


def aoi(d):
    return AOI_ADAPTER.validate_python(d)


def test_1000ft_buffer_area_within_half_percent():
    prep = prepare_aoi(aoi({"type": "point", "lon": -106.65, "lat": 35.08, "buffer_ft": 1000}), max_area_km2=BIG)
    expected = math.pi * 304.8**2
    actual = prep.area_km2 * 1e6
    assert abs(actual - expected) / expected < 0.005
    assert prep.kind == "point" and prep.buffer_ft == 1000


def test_line_buffer():
    prep = prepare_aoi(aoi({"type": "line", "coordinates": [[-106.7, 35.0], [-106.6, 35.0]], "buffer_ft": 100}),
                       max_area_km2=BIG)
    # ~9.1 km long x 61 m wide
    assert 0.5 < prep.area_km2 < 0.6


def test_axis_swap_detection():
    assert looks_swapped([(35.08, -106.65)])
    assert not looks_swapped([(-106.65, 35.08)])
    with pytest.raises(EnviroDataError) as ei:
        prepare_aoi(aoi({"type": "point", "lon": 35.08, "lat": -106.65}), max_area_km2=BIG)
    assert ei.value.code == "invalid_input" and "lat,lon" in ei.value.hint
    with pytest.raises(EnviroDataError):
        prepare_aoi(aoi({"type": "bbox", "bbox": [35.0, -106.7, 35.1, -106.6]}), max_area_km2=BIG)
    assert to_wms130_bbox((-106.7, 35.0, -106.6, 35.1)) == "35.0,-106.7,35.1,-106.6"


def test_nm_envelope_warning_not_error():
    prep = prepare_aoi(aoi({"type": "bbox", "bbox": [-74.1, 40.6, -73.9, 40.8]}), max_area_km2=BIG)
    assert any("outside New Mexico" in w for w in prep.warnings)
    assert outside_nm_warning((-106.7, 35.0, -106.6, 35.1)) is None


def test_bbox_validation():
    with pytest.raises(EnviroDataError):
        prepare_aoi(aoi({"type": "bbox", "bbox": [-106.6, 35.0, -106.7, 35.1]}), max_area_km2=BIG)
    with pytest.raises(EnviroDataError):
        prepare_aoi(aoi({"type": "bbox", "bbox": [-200, 35.0, -106.7, 35.1]}), max_area_km2=BIG)
    with pytest.raises(Exception):
        aoi({"type": "bbox", "bbox": [1, 2, 3]})


SQUARE = [[-106.7, 35.0], [-106.6, 35.0], [-106.6, 35.1], [-106.7, 35.1], [-106.7, 35.0]]


def test_geojson_variants():
    for geom in (
        {"type": "Polygon", "coordinates": [SQUARE]},
        {"type": "MultiPolygon", "coordinates": [[SQUARE]]},
        {"type": "Feature", "properties": {}, "geometry": {"type": "Polygon", "coordinates": [SQUARE]}},
        {"type": "FeatureCollection", "features": [{"type": "Feature", "geometry": {"type": "Polygon",
                                                                                    "coordinates": [SQUARE]}}]},
    ):
        prep = prepare_aoi(aoi({"type": "geojson", "geometry": geom}), max_area_km2=BIG)
        assert prep.kind == "geojson" and prep.parts == 1


def test_points_and_lines_need_buffer():
    with pytest.raises(EnviroDataError) as ei:
        prepare_aoi(aoi({"type": "geojson", "geometry": {"type": "Point", "coordinates": [-106.6, 35.0]}}),
                    max_area_km2=BIG)
    assert "buffer_ft" in ei.value.message
    prep = prepare_aoi(aoi({"type": "geojson", "buffer_ft": 500,
                            "geometry": {"type": "Point", "coordinates": [-106.6, 35.0]}}), max_area_km2=BIG)
    assert prep.area_km2 > 0


def test_union_or_fail_never_drops_parts():
    a = Polygon([(0, 0), (1, 0), (1, 1), (0, 1)])
    b = Polygon([(0.5, 0.5), (2, 0.5), (2, 2), (0.5, 2)])
    u = union_or_fail([a, b])
    assert u.geom_type == "Polygon" and u.contains(a) and u.contains(b)
    degenerate = Polygon([(0, 0), (1, 1), (2, 2), (0, 0)])  # zero-area
    with pytest.raises(EnviroDataError) as ei:
        union_or_fail([a, degenerate])
    assert ei.value.code == "aoi_union_failed" and ei.value.details["failed_parts"] == [1]


def test_multipart_after_union_accepted_per_part():
    far = [[-105.7, 35.0], [-105.6, 35.0], [-105.6, 35.1], [-105.7, 35.1], [-105.7, 35.0]]
    prep = prepare_aoi(aoi({"type": "geojson", "geometry": {"type": "MultiPolygon",
                                                            "coordinates": [[SQUARE], [far]]}}), max_area_km2=BIG)
    assert prep.parts == 2 and prep.method == "per_part" and prep.query_parts == 2
    assert prep.summary()["may_repeat_across_parts"] is True
    # Overlapping parts merge into one polygon and are accepted.
    near = [[-106.65, 35.05], [-106.5, 35.05], [-106.5, 35.15], [-106.65, 35.15], [-106.65, 35.05]]
    prep = prepare_aoi(aoi({"type": "geojson", "geometry": {"type": "MultiPolygon",
                                                            "coordinates": [[SQUARE], [near]]}}), max_area_km2=BIG)
    assert prep.parts == 1 and prep.method == "single"


def test_file_needs_files_dir_and_project_refused():
    with pytest.raises(EnviroDataError) as ei:
        prepare_aoi(aoi({"type": "file", "path": "x.geojson"}), max_area_km2=BIG)
    assert ei.value.code == "invalid_input" and "ENVIRODATA_FILES_DIR" in ei.value.message
    assert "ENVIRODATA_FILES_DIR" in ei.value.hint
    with pytest.raises(EnviroDataError) as ei:
        prepare_aoi(aoi({"type": "project", "project_id": 1}), max_area_km2=BIG)
    assert ei.value.code == "invalid_input" and "not available" in ei.value.message


def test_caps_vertices_parts_area():
    ring = [[-106.7 + i * 1e-5, 35.0 + (i % 2) * 1e-5] for i in range(5001)]
    with pytest.raises(EnviroDataError) as ei:
        prepare_aoi(aoi({"type": "geojson", "geometry": {"type": "Polygon", "coordinates": [ring]}}),
                    max_area_km2=BIG)
    assert ei.value.code == "aoi_too_large"
    polys = [[[[-106 + i, 35], [-105.9 + i, 35], [-105.9 + i, 35.1], [-106 + i, 35]]] for i in range(11)]
    with pytest.raises(EnviroDataError) as ei:
        prepare_aoi(aoi({"type": "geojson", "geometry": {"type": "MultiPolygon", "coordinates": polys}}),
                    max_area_km2=BIG)
    assert ei.value.code == "aoi_too_large"
    with pytest.raises(EnviroDataError) as ei:
        prepare_aoi(aoi({"type": "bbox", "bbox": [-109, 31.5, -103, 37]}), max_area_km2=25_000)
    assert ei.value.code == "aoi_too_large"


def test_non_finite_and_malformed():
    with pytest.raises(Exception):
        prepare_aoi(aoi({"type": "geojson", "geometry": {"type": "Polygon", "coordinates": [[["a", 1]]]}}),
                    max_area_km2=BIG)
    with pytest.raises(EnviroDataError):
        prepare_aoi(aoi({"type": "geojson", "geometry": {"type": "GeometryCollection", "geometries": []}}),
                    max_area_km2=BIG)


# ---- encoding -------------------------------------------------------------------------------
def _circle(n=800, r=0.05):
    return Polygon([(-106.6 + r * math.cos(2 * math.pi * i / n), 35.0 + r * math.sin(2 * math.pi * i / n))
                    for i in range(n)])


def test_bbox_uses_bbox_param():
    prep = prepare_aoi(aoi({"type": "bbox", "bbox": [-106.7, 35.0, -106.6, 35.1]}), max_area_km2=BIG)
    enc = encode_for_attributes(prep, path="/ogc/attributes/t")
    assert enc.params == {"bbox": "-106.700000,35.000000,-106.600000,35.100000"}


def test_small_ring_sent_as_single_ring():
    prep = prepare_aoi(aoi({"type": "geojson", "geometry": {"type": "Polygon", "coordinates": [SQUARE]}}),
                       max_area_km2=BIG)
    enc = encode_for_attributes(prep, path="/ogc/attributes/t")
    ring = json.loads(enc.params["aoi_coordinates"])
    validate_ring(ring)
    assert isinstance(ring[0][0], float) and not enc.simplified
    assert ring[0] == ring[-1]


def test_holes_dropped_with_warning_superset():
    hole = [[-106.68, 35.02], [-106.62, 35.02], [-106.62, 35.08], [-106.68, 35.08], [-106.68, 35.02]]
    prep = prepare_aoi(aoi({"type": "geojson", "geometry": {"type": "Polygon", "coordinates": [SQUARE, hole]}}),
                       max_area_km2=BIG)
    enc = encode_for_attributes(prep, path="/ogc/attributes/t")
    ring = json.loads(enc.params["aoi_coordinates"])
    # A single outer ring, never nested rings.
    assert all(isinstance(p[0], float) for p in ring)
    assert enc.holes_dropped == 1 and enc.superset and enc.warnings


def test_request_line_simplification_superset():
    poly = _circle(1500)
    from envirodata_mcp.geo.aoi import PreparedAOI

    prep = PreparedAOI(kind="geojson", geometry=poly, bbox=None, area_km2=geodesic_area_km2(poly))
    path = "/ogc/attributes/some_rather_long_table_name"
    other = {"limit": 25, "offset": 0}
    enc = encode_for_attributes(prep, path=path, other_params=other)
    assert enc.simplified and enc.superset and enc.tolerance_m is not None
    assert request_line_length("GET", path, {**other, **enc.params}) <= REQUEST_LINE_BUDGET
    result = ring_polygon(json.loads(enc.params["aoi_coordinates"]))
    assert result.contains(poly)


def test_simplify_superset_contains_original():
    poly = _circle(400, 0.2)
    for tol in (5.0, 50.0, 500.0):
        s = simplify_superset(poly, tol)
        assert s.contains(poly)
        assert len(s.exterior.coords) < len(poly.exterior.coords)


@pytest.mark.parametrize("bad", [
    [[0, 0], [1, 0], [0, 0]],  # too short
    [[0, 0], [1, 0], [1, 1], [0, 1]],  # not closed
    [[[0, 0], [1, 0], [1, 1], [0, 0]]],  # nested
    [[0, 0], [1, 0], [float("nan"), 1], [0, 0]],
    [[0, 0], [181, 0], [1, 1], [0, 0]],
])
def test_validate_ring_rejects(bad):
    with pytest.raises(EnviroDataError):
        validate_ring(bad)


def test_buffer_feet_returns_lonlat():
    from shapely.geometry import Point

    g = buffer_feet(Point(-106.6, 35.0), 1000)
    minx, miny, maxx, maxy = g.bounds
    assert -106.61 < minx < -106.59 and 34.99 < miny < 35.0


@pytest.mark.parametrize("d", [
    {"type": "geojson", "geometry": {"type": "Polygon", "coordinates": [
        [[35.0, -106.7], [35.0, -106.6], [35.1, -106.6], [35.1, -106.7], [35.0, -106.7]]]}},
    {"type": "geojson", "buffer_ft": 100, "geometry": {"type": "LineString", "coordinates": [
        [35.0, -106.7], [35.1, -106.6]]}},
    {"type": "line", "coordinates": [[35.0, -106.7], [35.1, -106.6]]},
])
def test_swap_detected_for_geojson_and_line(d):
    with pytest.raises(EnviroDataError) as ei:
        prepare_aoi(aoi(d), max_area_km2=BIG)
    assert ei.value.code == "invalid_input"
    assert "lat,lon" in ei.value.message and "lon,lat" in ei.value.hint


@pytest.mark.parametrize("coords", [[[-200.0, 35.0], [-106.6, 35.1]], [[float("inf"), 35.0], [-106.6, 35.1]]])
def test_line_out_of_range_still_rejected(coords):
    with pytest.raises(EnviroDataError) as ei:
        prepare_aoi(aoi({"type": "line", "coordinates": coords}), max_area_km2=BIG)
    assert ei.value.code == "invalid_input"
