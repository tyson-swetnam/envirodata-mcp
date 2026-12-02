"""Logging capture: no coordinates, filter values, query strings or bodies in any log line."""

from __future__ import annotations

import logging

import httpx
from mcp import Client

from envirodata_mcp.logging_setup import configure_logging
from envirodata_mcp.server import build_server
from tests.conftest import ORIGIN, attr_payload, make_state, row

MARK_LON, MARK_LAT = -106.6123457, 35.0987651
FILTER_VALUE = "ZZFilterValueMarker"


async def test_logs_have_no_coordinates_or_filter_values(settings, router, caplog):
    configure_logging("DEBUG")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)  # everything at DEBUG; only the forced httpx/httpcore levels protect us
    root.addHandler(caplog.handler)
    caplog.handler.setLevel(logging.DEBUG)
    server = build_server(settings, state=make_state(settings, router))
    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING
    router.get(f"{ORIGIN}/ogc/attributes/syn_air_sites").mock(return_value=httpx.Response(
        200, json=attr_payload([row(1, FILTER_VALUE)], total=1)))
    router.post(f"{ORIGIN}/ogc/identify").mock(return_value=httpx.Response(200, json={"results": {}}))
    router.get(f"{ORIGIN}/explore/api/placename-search").mock(return_value=httpx.Response(
        500, text="<p>boom</p>", headers={"content-type": "text/html"}))
    ring = [[MARK_LON, MARK_LAT], [MARK_LON + 0.01, MARK_LAT], [MARK_LON + 0.01, MARK_LAT + 0.01],
            [MARK_LON, MARK_LAT]]
    async with Client(server) as c:
        await c.call_tool("query_features", {
            "layer": 17, "aoi": {"type": "geojson", "geometry": {"type": "Polygon", "coordinates": [ring]}},
            "filters": [{"field": "county", "operator": "equals", "value": FILTER_VALUE}]})
        await c.call_tool("identify_point", {"lon": MARK_LON, "lat": MARK_LAT, "layers": [17]})
        await c.call_tool("geocode_place", {"query": FILTER_VALUE})
    text = caplog.text
    assert "/ogc/attributes/{table}" in text  # our template-only request line is logged
    for needle in ("106.61", "35.09", FILTER_VALUE, "aoi_coordinates", "filters=", "?", "HTTP Request"):
        assert needle not in text, needle
    # Our own request log carries only method, template, status, latency, count.
    lines = [r.getMessage() for r in caplog.records if r.name == "envirodata_mcp.http"]
    assert lines and all(len(m.split()) == 5 for m in lines)
