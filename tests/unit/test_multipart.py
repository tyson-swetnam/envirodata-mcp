"""Multi-part AOIs: hull shortcut vs per-part, per-part encoding, cursor and count helpers (design §3.4)."""

from __future__ import annotations

import base64
import json

import pytest
from pydantic import TypeAdapter
from shapely.geometry import MultiPolygon, Polygon, box

from envirodata_mcp.client.errors import EnviroDataError
from envirodata_mcp.geo.aoi import AOI, PreparedAOI, geodesic_area_km2, prepare_aoi
from envirodata_mcp.geo.encode import combine_encodings, encode_parts, validate_ring
from envirodata_mcp.tools.parts import (
    SKIPPED_ROW_WARNING,
    decode_cursor,
    encode_cursor,
    finalize_cursor,
    next_position,
    query_fingerprint,
    union_from_ids,
)

BIG = 1e9
_AOI = TypeAdapter(AOI)


def aoi(d):
    return _AOI.validate_python(d)


def sq(x0, y0, d=0.1):
    return [[x0, y0], [x0 + d, y0], [x0 + d, y0 + d], [x0, y0 + d], [x0, y0]]


def multi(*rings):
    return aoi({"type": "geojson", "geometry": {"type": "MultiPolygon", "coordinates": [[r] for r in rings]}})


# ---- preparation -----------------------------------------------------------------------------------
def test_close_parts_use_the_hull():
    prep = prepare_aoi(multi(sq(-106.7, 35.0), sq(-106.59, 35.0)), max_area_km2=BIG)
    assert prep.parts == 2 and prep.method == "hull" and prep.query_parts == 1
    hull = prep.query_polygons[0]
    assert hull.contains(prep.geometry)
    s = prep.summary()
    assert s["method"] == "hull" and s["superset"] is True and "may_repeat_across_parts" not in s
    assert any("convex hull" in w for w in prep.warnings)


def test_distant_parts_are_queried_per_part():
    prep = prepare_aoi(multi(sq(-106.7, 35.0), sq(-105.0, 36.0), sq(-104.0, 33.0)), max_area_km2=BIG)
    assert prep.method == "per_part" and prep.parts == 3 and prep.query_parts == 3
    assert isinstance(prep.geometry, MultiPolygon)
    s = prep.summary()
    assert s["method"] == "per_part" and s["superset"] is False and s["may_repeat_across_parts"] is True
    # area is the parts' area, not the hull's
    assert abs(prep.area_km2 - sum(geodesic_area_km2(p) for p in prep.query_polygons)) < 1e-6


def test_hull_over_the_area_cap_falls_back_to_per_part():
    rings = (sq(-106.7, 35.0), sq(-106.56, 35.0))  # hull about 1.2x the parts
    union_km2 = prepare_aoi(multi(*rings), max_area_km2=BIG).area_km2
    hull_km2 = geodesic_area_km2(box(-106.7, 35.0, -106.46, 35.1))
    assert hull_km2 <= 1.5 * union_km2
    cap = (union_km2 + hull_km2) / 2
    prep = prepare_aoi(multi(*rings), max_area_km2=cap)
    assert prep.method == "per_part"


def test_area_cap_applies_to_the_parts():
    with pytest.raises(EnviroDataError) as ei:
        prepare_aoi(multi(sq(-106.7, 35.0), sq(-104.0, 33.0)), max_area_km2=150)
    assert ei.value.code == "aoi_too_large"


def test_part_cap_ten():
    rings = [sq(-108 + i * 0.3, 34.0) for i in range(10)]
    prep = prepare_aoi(multi(*rings), max_area_km2=BIG)
    assert prep.parts == 10 and prep.method == "per_part"
    with pytest.raises(EnviroDataError) as ei:
        prepare_aoi(multi(*rings, sq(-104.0, 33.0)), max_area_km2=BIG)
    assert ei.value.code == "aoi_too_large"


def test_geodesic_area_ignores_ring_orientation():
    a = Polygon(sq(-106.7, 35.0))
    b = Polygon(list(reversed(sq(-105.0, 35.0))))
    assert geodesic_area_km2(MultiPolygon([a, b])) == pytest.approx(geodesic_area_km2(a) + geodesic_area_km2(b))


def test_prepared_aoi_constructor_defaults():
    poly = Polygon(sq(-106.7, 35.0))
    prep = PreparedAOI(kind="geojson", geometry=poly, bbox=None, area_km2=1.0)
    assert prep.method == "single" and prep.query_polygons == [poly]
    mp = MultiPolygon([poly, Polygon(sq(-105.0, 35.0))])
    assert PreparedAOI(kind="geojson", geometry=mp, bbox=None, area_km2=2.0).method == "per_part"


# ---- per-part encoding -------------------------------------------------------------------------------
def test_each_part_is_one_ring_and_holes_are_counted():
    outer, hole = sq(-106.7, 35.0), sq(-106.68, 35.02, 0.05)
    geom = {"type": "MultiPolygon", "coordinates": [[outer, hole], [sq(-105.0, 36.0)]]}
    prep = prepare_aoi(aoi({"type": "geojson", "geometry": geom}), max_area_km2=BIG)
    assert prep.method == "per_part" and prep.holes == 1
    encs = encode_parts(prep, path="/ogc/attributes/t", other_params={"limit": 25, "offset": 0})
    assert len(encs) == 2
    for e in encs:
        ring = json.loads(e.params["aoi_coordinates"])
        validate_ring(ring)  # a single outer ring each
    agg = combine_encodings(encs)
    assert agg.holes_dropped == 1 and agg.superset and len(agg.warnings) == 1


def test_bbox_is_never_split():
    prep = prepare_aoi(aoi({"type": "bbox", "bbox": [-106.7, 35.0, -106.6, 35.1]}), max_area_km2=BIG)
    assert prep.method == "single"
    assert "bbox" in encode_parts(prep, path="/ogc/attributes/t")[0].params


# ---- cursor --------------------------------------------------------------------------------------------
def test_cursor_round_trip():
    c = encode_cursor(2, 50, "abcdef0123456789")
    assert decode_cursor(c, 3) == (2, 50, "abcdef0123456789")
    assert "=" not in c and len(c) < 200


def _tamper(c, **changes):
    body = json.loads(base64.urlsafe_b64decode(c + "=" * (-len(c) % 4)))
    body.update(changes)
    return base64.urlsafe_b64encode(json.dumps(body).encode()).decode().rstrip("=")


@pytest.mark.parametrize("bad", [
    "", "!!!", "e30", "bm90IGpzb24", "x" * 600,
    _tamper(encode_cursor(1, 10, "q"), o=20),  # edited offset: checksum mismatch
    _tamper(encode_cursor(1, 10, "q"), p=0),
    _tamper(encode_cursor(1, 10, "q"), v=2),
    _tamper(encode_cursor(1, 10, "q"), o="10"),
    encode_cursor(5, 0, "q"),  # part index out of range for 3 parts
    encode_cursor(0, 2_000_000, "q"),
])
def test_cursor_rejects_malformed_and_tampered(bad):
    with pytest.raises(EnviroDataError) as ei:
        decode_cursor(bad, 3)
    assert ei.value.code == "invalid_input" and "cursor" in ei.value.message


def test_fingerprint_covers_layer_aoi_filters_order_fields():
    g = MultiPolygon([Polygon(sq(-106.7, 35.0)), Polygon(sq(-105.0, 35.0))])
    base = {"table": "t", "geometry": g, "filters": [("county", "equals", "Lea")], "logic": "AND",
            "order_by": None, "order_dir": "asc", "fields": None}
    fp = query_fingerprint(**base)
    assert fp == query_fingerprint(**base)
    variants = [
        {"table": "u"},
        {"geometry": MultiPolygon([Polygon(sq(-106.7, 35.0)), Polygon(sq(-104.0, 35.0))])},
        {"filters": [("county", "equals", "Eddy")]},
        {"logic": "OR"},
        {"order_by": "county"},
        {"fields": ["county"]},
    ]
    for v in variants:
        assert query_fingerprint(**{**base, **v}) != fp, v


def test_next_position():
    totals = [3, 0, 5, 0]
    assert next_position(totals, 0, 2) == (0, 2)
    assert next_position(totals, 0, 3) == (2, 0)  # skips the empty part
    assert next_position(totals, 2, 5) is None


def test_finalize_cursor_after_rows_were_cut():
    totals = [3, 4]
    data = {"total_count_by_part": totals, "cursor": encode_cursor(0, 1, "q"), "next_cursor": None,
            "rows": [{"id": 2, "aoi_part": 0}, {"id": 3, "aoi_part": 0}, {"id": 9, "aoi_part": 1}]}
    # the full page covered part 0 (offset 1..3) and the first row of part 1
    assert finalize_cursor(data) and decode_cursor(data["next_cursor"]) == (1, 1, "q")
    data["rows"] = data["rows"][:1]  # the budget cut two rows
    finalize_cursor(data)
    assert decode_cursor(data["next_cursor"]) == (0, 2, "q") and data["returned_count"] == 1
    data["rows"] = [{"id": 2, "aoi_part": 0}, {"id": 3, "aoi_part": 0}]
    finalize_cursor(data)
    assert decode_cursor(data["next_cursor"]) == (1, 0, "q")  # part 0 finished
    data["rows"] = []
    data["meta"] = {"warnings": []}
    finalize_cursor(data)
    # nothing kept: the first row cannot fit even alone, so it is skipped (never the same cursor again)
    assert decode_cursor(data["next_cursor"]) == (0, 2, "q") and data["returned_count"] == 0
    assert data["meta"]["warnings"] == [SKIPPED_ROW_WARNING]
    finalize_cursor(data)  # called again with nothing left to cut: unchanged
    assert decode_cursor(data["next_cursor"]) == (0, 2, "q") and data["meta"]["warnings"] == [SKIPPED_ROW_WARNING]
    last = {"total_count_by_part": [1, 0], "cursor": encode_cursor(0, 0, "q"), "next_cursor": None,
            "returned_count": 1, "rows": []}
    finalize_cursor(last)
    assert last["next_cursor"] is None  # the skipped row was the last one
    assert finalize_cursor({"rows": [], "total_count": 3}) is False


def test_union_from_ids():
    assert union_from_ids([([1, 2, 3], False, 3), ([3, 4], False, 2)]) == (4, True)
    assert union_from_ids([([1, 2], True, 5), ([2], False, 1)]) == (2, False)  # truncated -> lower bound
    assert union_from_ids([([1], False, 2)]) == (1, False)  # fewer ids than the count
