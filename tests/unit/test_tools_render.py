"""render_map through the MCP layer (in-memory client) with respx-mocked WMS responses.

Design §9.1 render_map, §10.1; eval §4.2 and M1b 12a-12d. All PNGs are generated here with
Pillow; coordinates are synthetic and nothing touches the network.
"""

from __future__ import annotations

import base64
import io
import logging
import math
import os
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from mcp import Client
from PIL import Image

from envirodata_mcp import render as R
from envirodata_mcp.config import load_settings
from envirodata_mcp.safety.disclaimer import ABSENCE_NOTE, CAVEAT, DISCLAIMER
from envirodata_mcp.server import build_server
from tests.conftest import ORIGIN, make_state

WMS17 = f"{ORIGIN}/ogc/wms/syn_air_sites"
WMS332 = f"{ORIGIN}/ogc/wms/syn_airnow"
WMS281 = f"{ORIGIN}/ogc/wms/syn_huc_basins"
AOI = {"type": "bbox", "bbox": [-106.7, 35.0, -106.6, 35.1]}
GETMAP_KEYS = {"SERVICE", "VERSION", "REQUEST", "LAYERS", "STYLES", "CRS", "BBOX", "WIDTH", "HEIGHT", "FORMAT",
               "TRANSPARENT"}


def png_bytes(img):
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def blank(w, h):
    return png_bytes(Image.new("RGBA", (w, h), (0, 0, 0, 0)))


def query(request):
    return {k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query, keep_blank_values=True).items()}


def wms(draw=None, legend=None, status=200):
    """A WMS endpoint: GetMap returns a PNG of the requested size (``draw(img)`` paints it),
    GetLegendGraphic returns ``legend`` bytes."""

    def handler(request):
        q = query(request)
        if q["REQUEST"] == "GetLegendGraphic":
            return httpx.Response(200, content=legend or blank(76, 20), headers={"content-type": "image/png"})
        img = Image.new("RGBA", (int(q["WIDTH"]), int(q["HEIGHT"])), (0, 0, 0, 0))
        if draw is not None:
            draw(img)
        return httpx.Response(status, content=png_bytes(img), headers={"content-type": "image/png"})

    return handler


def fill(color, region=None):
    def draw(img):
        r = region or (0, 0, img.size[0], img.size[1])
        img.paste(Image.new("RGBA", (r[2] - r[0], r[3] - r[1]), color), r[:2])

    return draw


@pytest.fixture
def srv(settings, router):
    return build_server(settings, state=make_state(settings, router))


async def call_raw(srv, args, progress=None):
    async with Client(srv) as c:
        return await c.call_tool("render_map", args, progress_callback=progress)


def images_of(res):
    return [b for b in res.content if b.type == "image"]


def decode(block):
    assert block.mime_type == "image/png"
    return Image.open(io.BytesIO(base64.b64decode(block.data))).convert("RGB")


def wms_calls(router):
    return [c.request for c in router.calls if c.request.url.path.startswith("/ogc/wms/")]


# ---- URL template and size ---------------------------------------------------------------------------
async def test_getmap_url_matches_template_and_axis_order(srv, router):
    route = router.get(WMS17).mock(side_effect=wms())
    res = await call_raw(srv, {"layers": [17], "aoi": AOI, "width": 512})
    assert not res.is_error, res.content[0].text
    q = query(route.calls[0].request)
    assert set(q) == GETMAP_KEYS
    assert q["SERVICE"] == "WMS" and q["VERSION"] == "1.3.0" and q["REQUEST"] == "GetMap"
    assert q["LAYERS"] == "syn_air_sites" and q["STYLES"] == "" and q["CRS"] == "EPSG:4326"
    assert q["FORMAT"] == "image/png" and q["TRANSPARENT"] == "true"
    out = res.structured_content
    minlon, minlat, maxlon, maxlat = out["bbox"]
    assert [float(v) for v in q["BBOX"].split(",")] == [minlat, minlon, maxlat, maxlon]  # WMS 1.3.0 lat/lon
    assert out["bbox"] == pytest.approx([-106.705, 34.995, -106.595, 35.105])
    expected_h = round(512 * (maxlat - minlat) / ((maxlon - minlon) * math.cos(math.radians((minlat + maxlat) / 2))))
    assert int(q["WIDTH"]) == out["width"] == 512 and int(q["HEIGHT"]) == out["height"] == expected_h
    # The path template is the only part of the URL that reaches the logs; the request line
    # carries no layer list or other parameters beyond the template.
    assert route.calls[0].request.url.path == "/ogc/wms/syn_air_sites"


async def test_non_square_size_follows_aoi(srv, router):
    router.get(WMS17).mock(side_effect=wms())
    res = await call_raw(srv, {"layers": [17], "aoi": {"type": "bbox", "bbox": [-106.9, 35.0, -106.5, 35.05]},
                               "width": 400})
    out = res.structured_content
    assert out["width"] == 400 and out["height"] < 100
    img = decode(images_of(res)[0])
    assert img.size == (out["width"], out["height"])


# ---- result shape -------------------------------------------------------------------------------------------
async def test_image_content_and_structured_output(srv, router):
    router.get(WMS17).mock(side_effect=wms(fill((255, 0, 0, 255), (0, 0, 40, 40))))
    async with Client(srv) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
        res = await c.call_tool("render_map", {"layers": ["syn_air_sites"], "aoi": AOI, "width": 256})
    schema = tools["render_map"].output_schema["properties"]
    assert {"bbox", "width", "height", "layers", "invisible_layers", "no_visible_features", "legends",
            "meta"} <= set(schema)
    assert tools["render_map"].annotations.read_only_hint is True
    assert not res.is_error
    assert res.content[0].type == "text"
    imgs = images_of(res)
    assert len(imgs) == 1
    out = res.structured_content
    img = decode(imgs[0])
    assert img.size == (out["width"], out["height"])
    assert img.getpixel((5, 5)) == (255, 0, 0)
    assert out["layers"] == [{"layer": {"id": 17, "name": "syn_air_sites", "title": out["layers"][0]["layer"]["title"]},
                              "position": 0, "status": "drawn"}]
    assert out["invisible_layers"] == [] and out["no_visible_features"] == [] and out["legends"] is None
    assert out["caveat"] == CAVEAT and out["absence_note"] is None
    assert out["image_bytes"] == len(base64.b64decode(imgs[0].data))
    assert "NOT the web map" in out["image_note"]
    meta = out["meta"]
    assert meta["disclaimer"] == DISCLAIMER and meta["retrieved_at"] and meta["requests"] == 1
    assert meta["provenance"][0]["endpoint"] == "/ogc/wms/{table}" and meta["provenance"][0]["table"] == "syn_air_sites"
    # No UI legend text is attached.
    assert "ui_legend" not in out and "classes" not in str(out)


async def test_compositing_order_first_layer_at_bottom(srv, router):
    router.get(WMS17).mock(side_effect=wms(fill((255, 0, 0, 255))))  # whole image red
    router.get(WMS332).mock(side_effect=wms(fill((0, 0, 255, 255), (0, 0, 10, 10))))  # blue corner
    res = await call_raw(srv, {"layers": [17, 332], "aoi": AOI, "width": 128, "draw_aoi": False})
    out = res.structured_content
    img = decode(images_of(res)[0])
    assert img.getpixel((2, 2)) == (0, 0, 255)  # second layer on top
    assert img.getpixel((60, 60)) == (255, 0, 0)
    assert [la["position"] for la in out["layers"]] == [0, 1]
    assert [la["layer"]["id"] for la in out["layers"]] == [17, 332]


async def test_draw_aoi_outline_on_top(srv, router):
    router.get(WMS17).mock(side_effect=wms())
    res = await call_raw(srv, {"layers": [17], "aoi": AOI, "width": 200})
    out = res.structured_content
    img = decode(images_of(res)[0])
    w, h = img.size
    minlon, minlat, maxlon, maxlat = out["bbox"]
    x = round((-106.7 - minlon) / (maxlon - minlon) * w)
    y = round((maxlat - 35.05) / (maxlat - minlat) * h)
    assert img.getpixel((x, y)) == R.AOI_COLOR[:3]
    assert img.getpixel((w // 2, h // 2)) == (255, 255, 255)
    off = await call_raw(srv, {"layers": [17], "aoi": AOI, "width": 200, "draw_aoi": False})
    assert decode(images_of(off)[0]).getpixel((x, y)) == (255, 255, 255)


async def test_multipart_aoi_outlines_each_part(srv, router):
    router.get(WMS17).mock(side_effect=wms())
    a = [[-106.9, 35.0], [-106.8, 35.0], [-106.8, 35.1], [-106.9, 35.1], [-106.9, 35.0]]
    b = [[-106.3, 35.4], [-106.2, 35.4], [-106.2, 35.5], [-106.3, 35.5], [-106.3, 35.4]]
    aoi = {"type": "geojson", "geometry": {"type": "MultiPolygon", "coordinates": [[a], [b]]}}
    res = await call_raw(srv, {"layers": [17], "aoi": aoi, "width": 400})
    assert not res.is_error, res.content[0].text
    out = res.structured_content
    assert out["aoi"]["parts"] == 2 and out["aoi"]["method"] == "extent"
    assert not any("convex hull" in w for w in out["meta"]["warnings"])
    img = decode(images_of(res)[0])
    w, h = img.size
    minlon, minlat, maxlon, maxlat = out["bbox"]

    def px(lon, lat):
        return round((lon - minlon) / (maxlon - minlon) * w), round((maxlat - lat) / (maxlat - minlat) * h)

    def near(lon, lat):  # the 2 px line may fall either side of the rounded pixel
        x, y = px(lon, lat)
        return {img.getpixel((x + dx, y)) for dx in (-1, 0, 1)}

    assert R.AOI_COLOR[:3] in near(-106.9, 35.05)  # left edge of part 1
    assert R.AOI_COLOR[:3] in near(-106.3, 35.45)  # left edge of part 2
    assert near(-106.55, 35.25) == {(255, 255, 255)}  # between the parts


# ---- blank images ----------------------------------------------------------------------------------------------
async def test_invisible_versus_no_visible_features(srv, router, monkeypatch):
    monkeypatch.setattr(R, "INVISIBLE_LAYERS", ("syn_huc_basins",))
    router.get(WMS281).mock(side_effect=wms())  # transparent: listed as invisible
    router.get(WMS332).mock(side_effect=wms())  # transparent: no visible features
    router.get(WMS17).mock(side_effect=wms(fill((255, 0, 0, 255), (0, 0, 5, 5))))
    res = await call_raw(srv, {"layers": [281, 332, 17], "aoi": AOI, "width": 128})
    out = res.structured_content
    assert out["invisible_layers"] == ["syn_huc_basins"] and out["invisible_note"] == R.INVISIBLE_NOTE
    assert out["no_visible_features"] == ["syn_airnow"]
    assert out["no_visible_features_note"] == "no visible features in view (may be empty or unstyled)"
    assert [la["status"] for la in out["layers"]] == ["invisible", "no_visible_features", "drawn"]
    assert out["absence_note"] == ABSENCE_NOTE


# ---- errors ------------------------------------------------------------------------------------------------
async def test_size_mismatch_is_upstream_error(srv, router):
    router.get(WMS17).mock(return_value=httpx.Response(200, content=blank(100, 100),
                                                       headers={"content-type": "image/png"}))
    res = await call_raw(srv, {"layers": [17], "aoi": AOI, "width": 256})
    assert res.is_error and not images_of(res)
    err = res.structured_content["error"]
    assert err["code"] == "upstream_error" and err["details"]["returned"] == [100, 100]


@pytest.mark.parametrize("resp, code", [
    (httpx.Response(500, text="<html><title>500 Internal Server Error</title></html>",
                    headers={"content-type": "text/html"}), "upstream_error"),
    (httpx.Response(200, text="<?xml version='1.0'?><ServiceExceptionReport><ServiceException>bad"
                              "</ServiceException></ServiceExceptionReport>",
                    headers={"content-type": "text/xml"}), "ogc_exception"),
    (httpx.Response(200, content=b"\xff\xd8\xff\xe0 not a png", headers={"content-type": "image/png"}),
     "upstream_error"),
    (httpx.Response(200, text="{}", headers={"content-type": "application/json"}), "upstream_error"),
])
async def test_non_png_responses_are_errors(srv, router, resp, code):
    router.get(WMS17).mock(return_value=resp)
    res = await call_raw(srv, {"layers": [17], "aoi": AOI})
    assert res.is_error and res.structured_content["error"]["code"] == code
    assert not images_of(res)


async def test_budget_checked_before_io(env, router):
    s = load_settings({**env, "ENVIRODATA_MAX_REQUESTS_PER_CALL": "3"})
    srv = build_server(s, state=make_state(s, router))
    for u in (WMS17, WMS332):
        router.get(u).mock(side_effect=wms())
    res = await call_raw(srv, {"layers": [17, 332], "aoi": AOI, "include_server_legend": True})
    err = res.structured_content["error"]
    assert res.is_error and err["code"] == "too_large" and err["details"]["estimated_requests"] == 4
    assert wms_calls(router) == []
    ok = await call_raw(srv, {"layers": [17, 332], "aoi": AOI})
    assert not ok.is_error and len(wms_calls(router)) == 2


@pytest.mark.parametrize("args", [
    {"layers": [], "aoi": AOI},
    {"layers": [17, 332, 281, 29, 17, 332], "aoi": AOI},
    {"layers": [17], "aoi": AOI, "width": 63},
    {"layers": [17], "aoi": AOI, "width": 2049},
    {"layers": [17], "aoi": {"type": "bbox", "bbox": [-106.6, 35.0, -106.7, 35.1]}},  # inverted
])
async def test_invalid_arguments(srv, router, args):
    res = await call_raw(srv, args)
    assert res.is_error and res.structured_content["error"]["code"] == "invalid_input"
    assert wms_calls(router) == []


async def test_unknown_and_hidden_layers_refused(env, router):
    s = load_settings({**env, "ENVIRODATA_ENABLE_HIDDEN_TABLES": "1"})
    srv = build_server(s, state=make_state(s, router))
    res = await call_raw(srv, {"layers": ["no_such_layer"], "aoi": AOI})
    assert res.is_error and res.structured_content["error"]["code"] == "not_found"
    res = await call_raw(srv, {"layers": ["syn_hidden_mines"], "aoi": AOI})
    assert res.is_error and res.structured_content["error"]["code"] == "invalid_input"
    assert wms_calls(router) == []


# ---- legends --------------------------------------------------------------------------------------------------
async def test_server_legend_capped_and_returned_as_images(srv, router, monkeypatch):
    monkeypatch.setattr(R, "INVISIBLE_LAYERS", ("syn_airnow",))
    tall = png_bytes(Image.new("RGBA", (70, 2662), (0, 128, 0, 255)))
    l17 = router.get(WMS17).mock(side_effect=wms(legend=tall))
    router.get(WMS332).mock(side_effect=wms())
    res = await call_raw(srv, {"layers": [17, 332], "aoi": AOI, "width": 128, "include_server_legend": True})
    assert not res.is_error, res.content[0].text
    out = res.structured_content
    imgs = images_of(res)
    assert len(imgs) == 3
    lg = {e["layer"]: e for e in out["legends"]}
    a = lg["syn_air_sites"]
    assert a["legend_truncated"] is True and (a["width"], a["height"]) == (70, R.MAX_LEGEND_PX)
    assert (a["original_width"], a["original_height"]) == (70, 2662) and a["image_index"] == 1
    assert decode(imgs[1]).size == (70, R.MAX_LEGEND_PX)
    b = lg["syn_airnow"]
    assert b["legend_truncated"] is False and b["image_index"] == 2 and "does not appear in the map" in b["note"]
    legend_q = [query(c.request) for c in l17.calls if query(c.request)["REQUEST"] == "GetLegendGraphic"][0]
    assert legend_q == {"SERVICE": "WMS", "VERSION": "1.3.0", "REQUEST": "GetLegendGraphic", "LAYER": "syn_air_sites",
                        "FORMAT": "image/png", "SLD_VERSION": "1.1.0", "STYLE": "default"}
    assert out["meta"]["requests"] == 4
    assert out["image_bytes"] == sum(len(base64.b64decode(i.data)) for i in imgs)


async def test_legend_failure_keeps_the_map(srv, router):
    def handler(request):
        q = query(request)
        if q["REQUEST"] == "GetLegendGraphic":
            return httpx.Response(500, text="<p>boom</p>", headers={"content-type": "text/html"})
        return httpx.Response(200, content=blank(int(q["WIDTH"]), int(q["HEIGHT"])),
                              headers={"content-type": "image/png"})

    router.get(WMS17).mock(side_effect=handler)
    res = await call_raw(srv, {"layers": [17], "aoi": AOI, "include_server_legend": True})
    assert not res.is_error
    out = res.structured_content
    assert len(images_of(res)) == 1
    assert out["legends"][0]["error"]["code"] == "upstream_error" and out["legends"][0]["image_index"] is None
    assert any("legend" in w for w in out["meta"]["warnings"])


async def test_image_byte_cap_leaves_out_legends(srv, router, monkeypatch):
    monkeypatch.setattr(R, "MAX_IMAGE_BYTES", 50_000)
    noisy = png_bytes(Image.frombytes("RGBA", (200, 200), os.urandom(200 * 200 * 4)))
    assert len(noisy) > 50_000
    router.get(WMS17).mock(side_effect=wms(legend=noisy))
    res = await call_raw(srv, {"layers": [17], "aoi": AOI, "width": 128, "include_server_legend": True})
    assert not res.is_error
    out = res.structured_content
    assert len(images_of(res)) == 1 and out["image_bytes"] <= 50_000
    assert out["legends"][0]["image_index"] is None and "size cap" in out["legends"][0]["note"]
    assert any("size cap" in w for w in out["meta"]["warnings"])


async def test_image_byte_cap_on_the_map_itself(srv, router, monkeypatch):
    monkeypatch.setattr(R, "MAX_IMAGE_BYTES", 2_000)

    def draw(img):
        img.paste(Image.frombytes("RGBA", img.size, os.urandom(img.size[0] * img.size[1] * 4)), (0, 0))

    router.get(WMS17).mock(side_effect=wms(draw))
    res = await call_raw(srv, {"layers": [17], "aoi": AOI, "width": 256})
    assert res.is_error and res.structured_content["error"]["code"] == "too_large"
    assert not images_of(res)


# ---- progress and logs ---------------------------------------------------------------------------------------
async def test_progress_per_layer(srv, router):
    router.get(WMS17).mock(side_effect=wms())
    router.get(WMS332).mock(side_effect=wms())
    prog = []

    async def pc(p, t, m):
        prog.append((p, t, m))

    res = await call_raw(srv, {"layers": [17, 332], "aoi": AOI}, progress=pc)
    assert not res.is_error
    assert [m for _, _, m in prog if m and m.startswith("layer ")] == ["layer 1 of 2", "layer 2 of 2"]


async def test_progress_increases_with_server_legends(srv, router):
    """MCP progress must increase: maps are sent first, then legends, and are numbered that way."""
    router.get(WMS17).mock(side_effect=wms())
    router.get(WMS332).mock(side_effect=wms())
    prog = []

    async def pc(p, t, m):
        prog.append((p, t, m))

    res = await call_raw(srv, {"layers": [17, 332], "aoi": AOI, "include_server_legend": True}, progress=pc)
    assert not res.is_error
    mine = [(p, t, m) for p, t, m in prog if m and (m.startswith(("layer ", "legend ")) or m == "done")]
    assert [m for _, _, m in mine] == ["layer 1 of 2", "layer 2 of 2", "legend 1 of 2", "legend 2 of 2", "done"]
    values = [p for p, _, _ in mine]
    assert values == sorted(values) and len(set(values)) == len(values)
    assert all(t == 4 for _, t, _ in mine)


@pytest.mark.parametrize("bbox", [[-109.0, 32.0, -103.0, 37.0], [-107.0, 34.0, -105.0, 36.0]])
async def test_overview_extent_is_not_limited_by_the_query_cap(srv, router, bbox):
    """A statewide or 2°x2° map is over the 25,000 km² query cap but within the map extent cap."""
    route = router.get(WMS17).mock(side_effect=wms())
    out = (await call_raw(srv, {"layers": [17], "aoi": {"type": "bbox", "bbox": bbox}})).structured_content
    assert "error" not in out, out
    assert route.call_count == 1 and out["aoi"]["area_km2"] > 25_000


async def test_extent_cap_for_maps(srv, router):
    route = router.get(WMS17).mock(side_effect=wms())
    out = (await call_raw(srv, {"layers": [17], "aoi": {"type": "bbox", "bbox": [-120.0, 25.0, -95.0, 45.0]}})
           ).structured_content
    assert out["error"]["code"] == "aoi_too_large" and "limit for maps" in out["error"]["message"]
    assert route.call_count == 0


async def test_logs_have_no_coordinates(srv, router, caplog):
    root = logging.getLogger()
    old = root.level
    root.setLevel(logging.DEBUG)
    root.addHandler(caplog.handler)
    caplog.handler.setLevel(logging.DEBUG)
    try:
        router.get(WMS17).mock(side_effect=wms())
        res = await call_raw(srv, {"layers": [17], "aoi": AOI})
        assert not res.is_error
    finally:
        root.removeHandler(caplog.handler)
        root.setLevel(old)
    text = caplog.text
    assert "/ogc/wms/{table}" in text
    assert "106.7" not in text and "35.1" not in text and "BBOX" not in text
