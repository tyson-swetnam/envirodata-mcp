"""Per-layer failure isolation, request-line checks, geocode envelope, result budget with
meta, crash logging and layer metadata cleaning (review fixes)."""

from __future__ import annotations

import json
import logging

import httpx
import pytest
from mcp import Client

from envirodata_mcp.catalog.store import LayerRecord
from envirodata_mcp.config import load_settings
from envirodata_mcp.safety.budget import PROVENANCE_WARNING, enforce_result_budget, serialize
from envirodata_mcp.safety.disclaimer import ABSENCE_NOTE
from envirodata_mcp.safety.provenance import CallContext
from envirodata_mcp.server import build_server
from envirodata_mcp.tools import public as P
from envirodata_mcp.tools.public import FILTER_LINE_HINT
from tests.conftest import ORIGIN, attr_payload, make_state, row
from tests.unit.test_tools import ATTR17, call, data_calls

ATTR29 = f"{ORIGIN}/ogc/attributes/dairies_dairies"
HTML500 = httpx.Response(500, text="<p>x</p>", headers={"content-type": "text/html"})


@pytest.fixture
def srv(settings, router):
    return build_server(settings, state=make_state(settings, router))


# ---- identify_point fallback ------------------------------------------------------------------
async def test_identify_fallback_one_failing_layer_does_not_abort(srv, router):
    router.post(f"{ORIGIN}/ogc/identify").mock(return_value=HTML500)
    router.get(ATTR17).mock(return_value=HTML500)
    router.get(ATTR29).mock(return_value=httpx.Response(200, json=attr_payload([row(1)], total=1)))
    out, err = await call(srv, "identify_point", {"lon": -106.65, "lat": 35.08, "layers": [17, 29]})
    assert not err, out
    assert out["method"] == "fallback_bbox"
    assert [r["layer"]["name"] for r in out["results"]] == ["dairies_dairies"]
    assert out["failed_layers"] == ["syn_air_sites"]
    assert "syn_air_sites" not in out["no_hits"]
    assert any("could not be checked" in w for w in out["meta"]["warnings"])


async def test_identify_fallback_non_object_payload(srv, router):
    router.post(f"{ORIGIN}/ogc/identify").mock(return_value=HTML500)
    router.get(ATTR17).mock(return_value=httpx.Response(200, json=[1, 2, 3]))
    router.get(ATTR29).mock(return_value=httpx.Response(200, json=attr_payload([row(1)], total=1)))
    out, err = await call(srv, "identify_point", {"lon": -106.65, "lat": 35.08, "layers": [17, 29]})
    assert not err, out
    assert out["failed_layers"] == ["syn_air_sites"] and len(out["results"]) == 1


async def test_identify_fallback_count_uses_total_count(srv, router):
    router.post(f"{ORIGIN}/ogc/identify").mock(return_value=HTML500)
    router.get(ATTR17).mock(return_value=httpx.Response(
        200, json=attr_payload([row(i) for i in range(4)], total=40)))
    out, err = await call(srv, "identify_point", {"lon": -106.65, "lat": 35.08, "layers": [17],
                                                   "max_per_layer": 3})
    assert not err
    r = out["results"][0]
    assert r["count"] == 40 and len(r["features"]) == 3 and r["truncated"] is True


# ---- summarize_area ------------------------------------------------------------------------------
@pytest.mark.parametrize("bad", [{"columns": ["id"]}, {"features": []}, ["not", "an", "object"]])
async def test_summarize_malformed_200_is_per_layer_error(srv, router, bad):
    router.get(ATTR17).mock(return_value=httpx.Response(200, json=bad))
    router.get(ATTR29).mock(return_value=httpx.Response(200, json=attr_payload([row(1)], total=5)))
    out, err = await call(srv, "summarize_area", {
        "aoi": {"type": "bbox", "bbox": [-106.7, 35.0, -106.6, 35.1]}, "layers": [17, 29]})
    assert not err, out
    by = {la["layer"]["id"]: la for la in out["layers"]}
    assert by[17]["error"]["code"] == "upstream_error" and by[17]["total_count"] is None
    assert by[29]["total_count"] == 5 and len(by[29]["rows"]) == 1


# ---- request line ----------------------------------------------------------------------------------
async def test_long_filters_without_aoi_fail_before_the_data_request(srv, router):
    route = router.get(ATTR17).mock(return_value=httpx.Response(200, json=attr_payload([row(1)], total=5)))
    filters = [{"field": "county", "operator": "equals", "value": "é" * 480} for _ in range(10)]
    out, err = await call(srv, "query_features", {"layer": 17, "filters": filters})
    assert err and out["error"]["code"] == "too_large"
    assert out["error"]["hint"] == FILTER_LINE_HINT
    assert route.call_count == 1  # only the field probe (limit=1); the data request is never sent


# ---- geocode_place envelope ------------------------------------------------------------------------
async def test_geocode_sets_catalog_version_and_absence_note(srv, router):
    router.get(f"{ORIGIN}/explore/api/placename-search").mock(
        return_value=httpx.Response(200, json={"groups": []}))
    out, err = await call(srv, "geocode_place", {"query": "Nowhereville"})
    assert not err
    assert out["results"] == [] and out["absence_note"] == ABSENCE_NOTE
    assert out["meta"]["catalog_version"]


async def test_geocode_catalog_failure_still_answers(settings, router):
    from envirodata_mcp.client.throttle import NullThrottle
    from envirodata_mcp.server import build_state

    async def no_sleep(_s):
        return None

    router.get(f"{ORIGIN}/").mock(return_value=HTML500)
    router.get(f"{ORIGIN}/explore/api/placename-search").mock(return_value=httpx.Response(200, json={
        "groups": [{"name": "Populated Place", "items": [
            {"id": 1, "name": "Faketown", "class": "Populated Place", "county": "Testa",
             "lon": -106.6, "lat": 35.1, "bbox": [-106.7, 35.0, -106.5, 35.2]}]}]}))
    server = build_server(settings, state=build_state(settings, throttle=NullThrottle(), sleep=no_sleep))
    out, err = await call(server, "geocode_place", {"query": "Faketown"})
    assert not err and out["results"][0]["name"] == "Faketown"
    assert out["meta"]["catalog_version"] is None and out["absence_note"] is None


# ---- result budget: meta is compacted too -----------------------------------------------------------
def _rec(i: int) -> LayerRecord:
    return LayerRecord(
        id=i, name=f"syn_table_with_a_rather_long_name_{i:03d}", title=f"Synthetic layer title number {i} " * 2,
        category="Reference", group_path=[], group_ids=[], geometry_type="POINT", geometry_class="point",
        geometry_class_source="catalog", srid=4326, unique_column="edb_id", downloadable=True,
        description_text="", source_links=[f"https://example.invalid/{'x' * 400}/{i}/{k}" for k in range(5)],
        style=None, starting_opacity=None, volatile=False, cadence_note=None, inferred_agency=[],
        personal_data_note=None, hidden=False,
    )


@pytest.mark.parametrize("max_chars", [2500, 5000, 10_000])
def test_budget_holds_with_35_provenance_entries(max_chars):
    call_ctx = CallContext(budget=None)
    for i in range(35):
        call_ctx.add_provenance(_rec(i), "/ogc/identify")
    data = {"results": [{"layer": {"id": 1}, "features": [{"a": "b"}]}], "truncated": False,
            "meta": call_ctx.meta().model_dump(mode="json")}
    assert len(serialize(data["meta"])) > max_chars
    out = enforce_result_budget(data, max_chars, row_paths=(("results", "*", "features"),))
    assert len(serialize(out)) <= max_chars
    meta = out["meta"]
    assert meta["provenance_truncated"] is True and PROVENANCE_WARNING in meta["warnings"]
    assert meta["provenance"] and meta["provenance"][0]["table"].startswith("syn_table")
    assert meta["provenance_omitted"] + len(meta["provenance"]) == 35
    assert meta["disclaimer"]  # the fixed texts are never cut


def test_meta_links_dropped_before_rows_are_cut():
    call_ctx = CallContext(budget=None)
    for i in range(12):
        call_ctx.add_provenance(_rec(i), "/ogc/attributes/{table}")
    data = {"rows": [{"a": i} for i in range(50)], "truncated": False,
            "meta": call_ctx.meta().model_dump(mode="json")}
    out = enforce_result_budget(data, 20_000, row_paths=(("rows",),))
    assert len(out["rows"]) == 50  # links went first; no row was cut
    prov = out["meta"]["provenance"]
    assert prov[0]["original_sources"] and not prov[5]["original_sources"]
    assert out["meta"]["provenance_omitted"] == 0


async def test_text_plus_structured_within_budget_for_every_result(env, router):
    s = load_settings({**env, "ENVIRODATA_MAX_RESULT_CHARS": "5000"})
    server = build_server(s, state=make_state(s, router))
    router.post(f"{ORIGIN}/ogc/identify").mock(return_value=httpx.Response(200, json={
        "results": {"syn_air_sites": [{"site_name": "S" * 450, "county": "Testa"}] * 10}}))
    async with Client(server) as c:
        res = await c.call_tool("identify_point", {"lon": -106.65, "lat": 35.08, "layers": [17, 29, 332],
                                                   "max_per_layer": 10})
    assert not res.is_error
    total = len(serialize(res.structured_content)) + sum(len(b.text) for b in res.content)
    assert total <= 5000
    assert res.structured_content["truncated"] is True


# ---- crash logging -----------------------------------------------------------------------------------
async def test_crash_logs_type_and_location_only(srv, router, caplog, monkeypatch):
    async def boom(*a, **k):
        raise ValueError("SECRETMARKER -106.61,35.09 filter=ZZVALUE")

    monkeypatch.setattr(P, "get_layer_info_impl", boom)
    caplog.set_level(logging.DEBUG)
    out, err = await call(srv, "get_layer_info", {"layer": 17})
    assert err and out["error"]["code"] == "upstream_error"
    assert "SECRETMARKER" not in json.dumps(out)
    assert "SECRETMARKER" not in caplog.text and "106.61" not in caplog.text
    assert "ValueError" in caplog.text and "test_tools_robustness.py" in caplog.text
    assert not any(r.exc_info for r in caplog.records)


async def test_schema_rejection_logs_field_names_only(srv, router, caplog):
    caplog.set_level(logging.DEBUG)
    out, err = await call(srv, "query_features", {"layer": 17, "filters": [
        {"field": "county", "operator": "like", "value": "ZZFILTERVALUE"}]})
    assert err and out["error"]["code"] == "invalid_filter"
    assert "ZZFILTERVALUE" not in caplog.text


# ---- layer metadata ----------------------------------------------------------------------------------
async def test_layer_resource_matches_get_layer_info_static_fields(srv, router):
    router.get(ATTR29).mock(return_value=httpx.Response(200, json=attr_payload([row(1)], total=5)))
    info, err = await call(srv, "get_layer_info", {"layer": 29})
    assert not err
    async with Client(srv) as c:
        res = await c.read_resource("envirodata://layer/29")
    layer = json.loads(res.contents[0].text)
    for key in ("download_formats", "blocked_reason", "source_links", "source_links_total", "description",
                "geometry_type", "srid", "unique_column"):
        assert layer[key] == info[key], key


def test_dirty_source_links_are_cleaned_on_load():
    dirty = "https://example.invalid/a‮gnp.exe​\U000E0049\U000E0067nore"
    rec = LayerRecord.from_ui({"id": 1, "name": "syn_x", "source_links": [
        dirty, "javascript:alert(1)", "https://xn--e1afmkfd.example.invalid/ok", "https://exaаmple.invalid/x"]})
    for link in rec.source_links:
        assert link.isascii() and link.isprintable()
    assert rec.source_links[0] == "https://example.invalid/agnp.exenore"
    assert len(rec.source_links) == 2
    info = P.layer_static_info(rec)
    assert info["source_links"] == rec.source_links


async def test_category_warning_only_when_category_used(srv, router):
    out, err = await call(srv, "search_layers", {"category": "Reference"})
    assert not err
    assert any("categories not found" in w for w in out["meta"]["warnings"])
    out, err = await call(srv, "search_layers", {"query": "air"})
    assert not any("categor" in w for w in out["meta"]["warnings"])
    assert len(data_calls(router)) == 0


async def test_lone_surrogate_cell_does_not_break_the_transport(srv, router):
    body = json.dumps(attr_payload([row(1, "Te\ud800sta")], total=1))  # json.dumps escapes it as \ud800
    assert "\\ud800" in body
    router.get(ATTR17).mock(return_value=httpx.Response(200, content=body.encode(),
                                                        headers={"content-type": "application/json"}))
    async with Client(srv) as c:
        res = await c.call_tool("query_features", {"layer": 17})
    assert not res.is_error
    assert res.structured_content["rows"][0]["county"] == "Testa"
    res.model_dump_json()  # what the stdio writer does; must not raise
