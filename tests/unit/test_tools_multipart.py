"""Multi-part AOIs through the MCP layer: per-part paging, cursors, union counts, summarize_area and
get_field_values (design §3.4, §9.1). Upstream is respx-mocked; no network."""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from mcp import Client
from pydantic import TypeAdapter

from envirodata_mcp.config import load_settings
from envirodata_mcp.geo.aoi import AOI, prepare_aoi
from envirodata_mcp.safety.budget import serialize
from envirodata_mcp.server import build_server
from envirodata_mcp.tools.parts import decode_cursor
from envirodata_mcp.tools.public import UNION_LOWER_WARNING
from tests.conftest import ORIGIN, attr_payload, make_state, row

ATTR17 = f"{ORIGIN}/ogc/attributes/syn_air_sites"


def sq(x0, y0, d=0.1):
    return [[x0, y0], [x0 + d, y0], [x0 + d, y0 + d], [x0, y0 + d], [x0, y0]]


WEST, EAST = sq(-106.7, 35.0), sq(-105.0, 36.0)
MULTI = {"type": "geojson", "geometry": {"type": "MultiPolygon", "coordinates": [[WEST], [EAST]]}}
MULTI_OTHER = {"type": "geojson", "geometry": {"type": "MultiPolygon", "coordinates": [[WEST], [sq(-104.0, 33.0)]]}}
CLOSE = {"type": "geojson", "geometry": {"type": "MultiPolygon",
                                         "coordinates": [[WEST], [sq(-106.59, 35.0)]]}}


def part_labels(aoi_dict):
    """'west'/'east' for each query polygon, in the order the server will use."""
    prep = prepare_aoi(TypeAdapter(AOI).validate_python(aoi_dict), max_area_km2=1e9)
    return ["west" if p.centroid.x < -105.5 else "east" for p in prep.query_polygons]


def params(request):
    return {k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()}


def label_of(qs):
    ring = json.loads(qs["aoi_coordinates"])
    assert isinstance(ring[0][0], float)  # one outer ring, never nested
    return "west" if ring[0][0] < -105.5 else "east"


class Upstream:
    """A synthetic /ogc/attributes that answers per AOI part (and ids_only)."""

    def __init__(self, rows_by_label, totals=None, truncate_ids=()):
        self.rows = rows_by_label
        self.totals = totals or {}
        self.truncate_ids = set(truncate_ids)
        self.requests: list[dict[str, str]] = []

    def __call__(self, request):
        qs = params(request)
        if "aoi_coordinates" not in qs:  # field probe (limit=1, no AOI)
            return httpx.Response(200, json=attr_payload([row(1)], total=50))
        self.requests.append(qs)
        label = label_of(qs)
        rows = self.rows[label]
        total = self.totals.get(label, len(rows))
        if qs.get("ids_only") == "1":
            lim = int(qs.get("limit", 100))
            ids = [r["id"] for r in rows][:lim]
            trunc = label in self.truncate_ids or total > lim
            if label in self.truncate_ids:
                ids = ids[:1]
            return httpx.Response(200, json={"synthetic": True, "ids": ids, "row_keys": ["id"],
                                             "returned_count": len(ids), "truncated": trunc})
        off, lim = int(qs["offset"]), int(qs["limit"])
        return httpx.Response(200, json=attr_payload(rows[off:off + lim], total=total))

    def pages(self):
        return [r for r in self.requests if r.get("ids_only") != "1"]

    def id_requests(self):
        return [r for r in self.requests if r.get("ids_only") == "1"]


@pytest.fixture
def srv(settings, router):
    return build_server(settings, state=make_state(settings, router))


async def call(srv, name, args, progress=None):
    async with Client(srv) as c:
        res = await c.call_tool(name, args, progress_callback=progress)
    if res.is_error:
        return res.structured_content, True
    return res.structured_content, False


def ordered(labels, first, second):
    """Assign row lists to the server's part order: part 0 gets ``first``."""
    return {labels[0]: first, labels[1]: second}


# ---- query_features: paging ----------------------------------------------------------------------------
async def test_per_part_pages_round_trip_with_dedupe(srv, router):
    labels = part_labels(MULTI)
    # Feature 3 lies in both parts (crosses the gap).
    up = Upstream(ordered(labels, [row(1), row(2), row(3)], [row(3), row(10), row(11), row(12)]))
    router.get(ATTR17).mock(side_effect=up)
    prog = []

    async def pc(p, t, m):
        prog.append(m)

    out, err = await call(srv, "query_features", {"layer": 17, "aoi": MULTI, "limit": 2}, progress=pc)
    assert not err, out
    assert out["aoi"]["method"] == "per_part" and out["aoi"]["parts"] == 2
    assert out["aoi"]["may_repeat_across_parts"] is True
    assert out["total_count_by_part"] == [3, 4] and out["total_count_upper_bound"] == 7
    assert out["total_count"] == 6 and out["count_exactness"] == "exact"  # union via ids_only
    assert out["offset"] is None and out["next_offset"] is None
    assert [r["id"] for r in out["rows"]] == [1, 2] and {r["aoi_part"] for r in out["rows"]} == {0}
    assert "part 1 of 2" in prog and "part 2 of 2" in prog
    # ids_only asks for total + 1 so a complete list is not truncated
    assert sorted(int(r["limit"]) for r in up.id_requests()) == [4, 5]
    assert all("order_by" not in r for r in up.id_requests())

    seen = [(r["id"], r["aoi_part"]) for r in out["rows"]]
    cursor = out["next_cursor"]
    pages = 1
    while cursor:
        assert len(cursor) <= 500
        out, err = await call(srv, "query_features", {"layer": 17, "aoi": MULTI, "limit": 2, "cursor": cursor})
        assert not err, out
        assert out["cursor"] == cursor
        seen += [(r["id"], r["aoi_part"]) for r in out["rows"]]
        cursor = out["next_cursor"]
        pages += 1
        assert pages < 10
    # Page 2 is [3 (part 0)] plus part 1's first row, which is feature 3 again: removed in the page.
    assert seen == [(1, 0), (2, 0), (3, 0), (10, 1), (11, 1), (12, 1)]
    assert pages == 4
    # Every page request sent exactly one part ring and a plain offset within that part.
    assert all(int(r["offset"]) <= 4 for r in up.pages())


async def test_page_continues_into_next_part(srv, router):
    labels = part_labels(MULTI)
    up = Upstream(ordered(labels, [row(1)], [row(5), row(6), row(7)]))
    router.get(ATTR17).mock(side_effect=up)
    out, err = await call(srv, "query_features", {"layer": 17, "aoi": MULTI, "limit": 3})
    assert not err
    assert [(r["id"], r["aoi_part"]) for r in out["rows"]] == [(1, 0), (5, 1), (6, 1)]
    assert decode_cursor(out["next_cursor"])[:2] == (1, 2)
    page_reqs = up.pages()
    assert [(int(r["limit"]), int(r["offset"])) for r in page_reqs] == [(3, 0), (2, 0)]


async def test_empty_first_part_is_skipped(srv, router):
    labels = part_labels(MULTI)
    up = Upstream(ordered(labels, [], [row(5), row(6)]))
    router.get(ATTR17).mock(side_effect=up)
    out, err = await call(srv, "query_features", {"layer": 17, "aoi": MULTI, "limit": 5})
    assert not err
    assert [r["id"] for r in out["rows"]] == [5, 6] and out["next_cursor"] is None
    assert out["total_count"] == 2 and out["count_exactness"] == "exact"
    assert up.id_requests() == []  # only one non-empty part: its count is the union


async def test_limit_zero_counts_only(srv, router):
    labels = part_labels(MULTI)
    up = Upstream(ordered(labels, [row(1), row(2)], [row(2), row(3)]))
    router.get(ATTR17).mock(side_effect=up)
    out, err = await call(srv, "query_features", {"layer": 17, "aoi": MULTI, "limit": 0})
    assert not err
    assert out["rows"] == [] and out["next_cursor"] is None
    assert out["total_count"] == 3 and out["total_count_by_part"] == [2, 2]
    assert all(r["limit"] == "1" for r in up.pages())


# ---- query_features: cursor checks -------------------------------------------------------------------------
async def test_cursor_mismatch_rejected_before_data_requests(srv, router):
    labels = part_labels(MULTI)
    up = Upstream(ordered(labels, [row(1), row(2), row(3)], [row(4)]))
    router.get(ATTR17).mock(side_effect=up)
    out, _ = await call(srv, "query_features", {"layer": 17, "aoi": MULTI, "limit": 1})
    cursor = out["next_cursor"]
    n = len(up.requests)
    other_up = Upstream({"west": [row(1)], "east": [row(9)]})
    router.get(f"{ORIGIN}/ogc/attributes/syn_airnow").mock(side_effect=other_up)
    for args in (
        {"layer": 17, "aoi": MULTI_OTHER, "limit": 1, "cursor": cursor},  # different AOI
        {"layer": 332, "aoi": MULTI, "limit": 1, "cursor": cursor},  # different layer
    ):
        out, err = await call(srv, "query_features", args)
        assert err and out["error"]["code"] == "invalid_input" and "different query" in out["error"]["message"]
    assert len(up.requests) == n and other_up.requests == []


async def test_cursor_with_changed_filters_rejected(srv, router):
    labels = part_labels(MULTI)
    up = Upstream(ordered(labels, [row(1), row(2)], [row(4)]))
    router.get(ATTR17).mock(side_effect=up)
    base = {"layer": 17, "aoi": MULTI, "limit": 1,
            "filters": [{"field": "county", "operator": "equals", "value": "Testa"}]}
    out, err = await call(srv, "query_features", base)
    assert not err, out
    cursor = out["next_cursor"]
    out, err = await call(srv, "query_features", {**base, "cursor": cursor})
    assert not err  # same query: accepted
    for change in ({"filters": [{"field": "county", "operator": "equals", "value": "Other"}]},
                   {"order_by": "county"}, {"fields": ["county"]}):
        out, err = await call(srv, "query_features", {**base, **change, "cursor": cursor})
        assert err and out["error"]["code"] == "invalid_input", change


async def test_cursor_and_offset_rules(srv, router):
    router.get(ATTR17).mock(return_value=httpx.Response(200, json=attr_payload([row(1)], total=1)))
    out, err = await call(srv, "query_features", {"layer": 17, "aoi": MULTI, "offset": 3})
    assert err and "cursor" in out["error"]["hint"]
    out, err = await call(srv, "query_features", {"layer": 17, "aoi": CLOSE, "cursor": "abc"})
    assert err and "offset" in out["error"]["hint"]  # a hull AOI pages with offset
    out, err = await call(srv, "query_features", {"layer": 17, "aoi": MULTI, "cursor": "abc"})
    assert err and "malformed" in out["error"]["message"]
    assert len([c for c in router.calls if c.request.url.path.startswith("/ogc/attributes")]) == 0


# ---- query_features: counts ------------------------------------------------------------------------------------
async def test_upper_bound_when_parts_are_large(srv, router):
    labels = part_labels(MULTI)
    up = Upstream(ordered(labels, [row(1)], [row(2)]), totals=ordered(labels, 6000, 5000))
    router.get(ATTR17).mock(side_effect=up)
    out, err = await call(srv, "query_features", {"layer": 17, "aoi": MULTI, "limit": 1})
    assert not err
    assert up.id_requests() == []
    assert out["total_count"] == 11000 and out["count_exactness"] == "upper_bound"
    assert out["total_count_upper_bound"] == 11000 and out["total_count_by_part"] == [6000, 5000]
    assert any("upper bound" in w for w in out["meta"]["warnings"])


async def test_truncated_id_list_makes_union_approximate(srv, router):
    labels = part_labels(MULTI)
    up = Upstream(ordered(labels, [row(1), row(2), row(3)], [row(4), row(5)]), truncate_ids=[labels[0]])
    router.get(ATTR17).mock(side_effect=up)
    out, err = await call(srv, "query_features", {"layer": 17, "aoi": MULTI, "limit": 0})
    assert not err
    assert out["count_exactness"] == "approximate" and out["total_count"] == 3  # 1 + 2 ids: a lower bound
    assert UNION_LOWER_WARNING in out["meta"]["warnings"]


async def test_failed_union_request_falls_back_to_upper_bound(srv, router):
    labels = part_labels(MULTI)
    up = Upstream(ordered(labels, [row(1)], [row(2)]))

    def handler(request):
        if params(request).get("ids_only") == "1":
            return httpx.Response(500, text="<p>x</p>", headers={"content-type": "text/html"})
        return up(request)

    router.get(ATTR17).mock(side_effect=handler)
    out, err = await call(srv, "query_features", {"layer": 17, "aoi": MULTI, "limit": 0})
    assert not err
    assert out["count_exactness"] == "upper_bound" and out["total_count"] == 2


async def test_request_estimate_checked_before_io(env, router):
    s = load_settings({**env, "ENVIRODATA_MAX_REQUESTS_PER_CALL": "5"})
    server = build_server(s, state=make_state(s, router))
    three = {"type": "geojson", "geometry": {"type": "MultiPolygon",
                                             "coordinates": [[WEST], [EAST], [sq(-104.0, 33.0)]]}}
    out, err = await call(server, "query_features", {"layer": 17, "aoi": three})
    assert err and out["error"]["code"] == "too_large"
    assert out["error"]["details"]["estimated_requests"] == 6
    assert len([c for c in router.calls if c.request.url.path.startswith("/ogc/attributes")]) == 0


async def test_hull_uses_single_part_paging(srv, router):
    route = router.get(ATTR17).mock(return_value=httpx.Response(200, json=attr_payload([row(1), row(2)], total=9)))
    out, err = await call(srv, "query_features", {"layer": 17, "aoi": CLOSE, "limit": 2})
    assert not err
    assert out["aoi"]["method"] == "hull" and out["aoi"]["superset"] is True and out["aoi"]["parts"] == 2
    assert out["next_offset"] == 2 and out["next_cursor"] is None and out["total_count_by_part"] is None
    assert len(route.calls) == 1
    ring = json.loads(params(route.calls[0].request)["aoi_coordinates"])
    xs = [p[0] for p in ring]
    assert min(xs) <= -106.7 and max(xs) >= -106.49  # one ring spanning both parts


async def test_result_budget_cut_recomputes_next_cursor(env, router):
    s = load_settings({**env, "ENVIRODATA_MAX_RESULT_CHARS": "8000"})
    server = build_server(s, state=make_state(s, router))
    labels = part_labels(MULTI)
    big = [row(i, **{"Site Name": "N" * 400}) for i in range(1, 61)]
    up = Upstream(ordered(labels, big, [row(100)]))
    router.get(ATTR17).mock(side_effect=up)
    async with Client(server) as c:
        res = await c.call_tool("query_features", {"layer": 17, "aoi": MULTI, "limit": 60})
    out = res.structured_content
    assert len(serialize(out)) + len(res.content[0].text) <= 8000
    assert out["truncated"] is True and 0 < out["returned_count"] < 60
    assert out["returned_count"] == len(out["rows"])
    assert decode_cursor(out["next_cursor"])[:2] == (0, out["returned_count"])


# ---- summarize_area --------------------------------------------------------------------------------------------
async def test_summarize_area_multi_part(srv, router):
    labels = part_labels(MULTI)
    up17 = Upstream(ordered(labels, [row(1), row(2)], [row(2), row(3), row(4)]))
    router.get(ATTR17).mock(side_effect=up17)
    router.get(f"{ORIGIN}/ogc/attributes/syn_airnow").mock(
        side_effect=Upstream({"west": [], "east": []}))
    router.get(f"{ORIGIN}/ogc/attributes/dairies_dairies").mock(return_value=httpx.Response(
        500, text="<p>x</p>", headers={"content-type": "text/html"}))
    prog = []

    async def pc(p, t, m):
        prog.append((p, t, m))

    out, err = await call(srv, "summarize_area", {"aoi": MULTI, "layers": [17, 332, 29], "rows_per_layer": 3},
                          progress=pc)
    assert not err, out
    assert out["aoi"]["method"] == "per_part"
    by = {la["layer"]["id"]: la for la in out["layers"]}
    assert by[17]["total_count_by_part"] == [2, 3] and by[17]["total_count_upper_bound"] == 5
    assert by[17]["total_count"] == 4 and by[17]["count_exactness"] == "exact"
    assert [(r["id"], r["aoi_part"]) for r in by[17]["rows"]] == [(1, 0), (2, 0), (3, 1)]  # deduped
    assert by[29]["error"]["code"] == "upstream_error"  # per-layer isolation
    assert out["zero_count_layers"] == ["syn_airnow"]
    msgs = [m for _, _, m in prog if m and m.startswith("layer ")]
    # layer 3 fails on its first part, so its second part is never requested
    assert msgs[:2] == ["layer 1 of 3, part 1 of 2", "layer 1 of 3, part 2 of 2"] and len(msgs) == 5


async def test_summarize_area_dedupes_when_id_is_not_a_default_column(srv, router):
    """With more than 15 columns and ``id`` after the 15th, the rows still carry ``id`` so a
    feature found by two AOI parts is listed once."""
    cols = [f"c{i}" for i in range(16)] + ["id", "mvt_id"]
    display = [f"C{i}" for i in range(16)] + ["id", "mvt_id"]
    aliases = {f"c{i}": f"C{i}" for i in range(16)}

    def wide(i):
        return {**{f"C{k}": f"v{k}" for k in range(16)}, "id": i, "mvt_id": i}

    rows = {"west": [wide(7), wide(8)], "east": [wide(7), wide(9)]}

    def handler(request):
        qs = params(request)
        side = label_of(qs)
        if qs.get("ids_only") == "1":
            ids = [r["id"] for r in rows[side]]
            return httpx.Response(200, json={"synthetic": True, "ids": ids, "row_keys": ["id"],
                                             "returned_count": len(ids), "truncated": False})
        return httpx.Response(200, json=attr_payload(rows[side], total=2, columns=cols, display=display,
                                                     aliases=aliases))

    router.get(ATTR17).mock(side_effect=handler)
    out, err = await call(srv, "summarize_area", {"aoi": MULTI, "layers": [17], "rows_per_layer": 10})
    assert not err, out
    layer = out["layers"][0]
    ids = [r["id"] for r in layer["rows"]]
    assert sorted(ids) == [7, 8, 9] and len(ids) == len(set(ids))
    assert layer["total_count"] == 3


async def test_summarize_area_skips_union_counts_when_budget_is_tight(env, router):
    s = load_settings({**env, "ENVIRODATA_MAX_REQUESTS_PER_CALL": "4"})
    server = build_server(s, state=make_state(s, router))
    labels = part_labels(MULTI)
    up = Upstream(ordered(labels, [row(1)], [row(2)]))
    router.get(ATTR17).mock(side_effect=up)
    router.get(f"{ORIGIN}/ogc/attributes/syn_airnow").mock(side_effect=Upstream(ordered(labels, [row(1)], [row(2)])))
    out, err = await call(server, "summarize_area", {"aoi": MULTI, "layers": [17, 332]})
    assert not err, out
    assert all(la["count_exactness"] == "upper_bound" and la["total_count"] == 2 for la in out["layers"])
    assert any("skipped" in w for w in out["meta"]["warnings"])
    assert out["meta"]["requests"] == 4


# ---- get_field_values --------------------------------------------------------------------------------------------
async def test_get_field_values_merges_parts(srv, router):
    router.get(ATTR17).mock(return_value=httpx.Response(200, json=attr_payload([row(1)], total=5)))
    answers = {"west": {"values": ["Lea", "Eddy"], "truncated": False},
               "east": {"values": ["Eddy", "Chaves"], "truncated": False}}

    def handler(request):
        return httpx.Response(200, json=answers[label_of(params(request))])

    vals = router.get(f"{ATTR17}/values").mock(side_effect=handler)
    out, err = await call(srv, "get_field_values", {"layer": 17, "field": "County", "aoi": MULTI})
    assert not err, out
    assert len(vals.calls) == 2
    assert out["values"] == ["Chaves", "Eddy", "Lea"] and out["truncated"] is False
    assert out["aoi"]["method"] == "per_part"
    out, _ = await call(srv, "get_field_values", {"layer": 17, "field": "County", "aoi": MULTI, "limit": 2})
    assert out["values"] == ["Chaves", "Eddy"] and out["truncated"] is True
    answers["east"]["truncated"] = True
    out, _ = await call(srv, "get_field_values", {"layer": 17, "field": "County", "aoi": MULTI})
    assert out["truncated"] is True and out["truncated_by_server"] is True
