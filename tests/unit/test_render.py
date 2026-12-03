"""render.py helpers (design §9.1 render_map, eval §4.2 and M1b 12a-12d): frame and size,
the exact WMS parameters, guarded PNG decoding, compositing, outline, legend cap, byte cap.
All images are generated in the tests with Pillow; nothing touches the network."""

from __future__ import annotations

import io
import math
import os

import pytest
from PIL import Image
from shapely.geometry import MultiPolygon, box

from envirodata_mcp import render as R
from envirodata_mcp.client.errors import EnviroDataError


def png(w, h, fill=(0, 0, 0, 0), rect=None, rect_fill=(255, 0, 0, 255), mode="RGBA"):
    img = Image.new(mode, (w, h), fill)
    if rect is not None:
        img.paste(Image.new(mode, (rect[2] - rect[0], rect[3] - rect[1]), rect_fill), rect[:2])
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def noise(w, h):
    return Image.frombytes("RGBA", (w, h), os.urandom(w * h * 4))


# ---- size and frame -----------------------------------------------------------------------------
def test_height_formula_matches_spec():
    bbox = (-109.0, 34.0, -103.0, 35.0)
    w, h = R.image_size(bbox, 768)
    assert w == 768
    assert h == round(768 * 1.0 / (6.0 * math.cos(math.radians(34.5))))
    # eval 12a: this bbox at width 768 gave 768x155.
    assert h == 155


def test_height_clamped_reduces_width_to_keep_aspect():
    bbox = (-104.0, 31.0, -103.9, 37.0)  # tall and narrow
    w, h = R.image_size(bbox, 2048)
    ratio = 6.0 / (0.1 * math.cos(math.radians(34.0)))
    assert h == 2048 and w == round(2048 / ratio)
    assert abs(h / w - ratio) / ratio < 0.02


def test_frame_pads_five_percent_and_validates():
    f = R.map_frame((-106.0, 35.0, -105.0, 36.0), 512)
    assert f.bbox == pytest.approx((-106.05, 34.95, -104.95, 36.05))
    assert f.width == 512 and f.height == round(512 * 1.1 / (1.1 * math.cos(math.radians(35.5))))
    assert not f.widened


def test_frame_widens_extent_instead_of_distorting():
    # Very wide and flat: the natural height is below 64 px, so the latitude extent grows.
    wide = R.map_frame((-109.0, 34.0, -103.0, 34.001), 512)
    assert wide.height == 64 and wide.width == 512 and wide.widened
    assert R._ratio(wide.bbox) == pytest.approx(64 / 512, rel=1e-3)
    # Very tall and thin: height clamps at 2048 and the width would drop below 64.
    tall = R.map_frame((-104.0, 31.5, -103.9999, 36.9), 2048)
    assert tall.height == 2048 and tall.width == 64 and tall.widened
    assert R._ratio(tall.bbox) == pytest.approx(2048 / 64, rel=1e-3)


@pytest.mark.parametrize("bbox", [
    (-103.0, 34.0, -104.0, 35.0),  # inverted lon
    (-104.0, 35.0, -103.0, 34.0),  # inverted lat
    (-104.0, 34.0, -104.0, 35.0),  # degenerate
    (-200.0, 34.0, -103.0, 35.0),  # out of range
    (-104.0, float("nan"), -103.0, 35.0),
])
def test_bbox_validated_locally(bbox):
    with pytest.raises(EnviroDataError) as e:
        R.validate_bbox(bbox)
    assert e.value.code == "invalid_input"


@pytest.mark.parametrize("width", [63, 2049])
def test_width_range(width):
    with pytest.raises(EnviroDataError):
        R.map_frame((-106.0, 35.0, -105.0, 36.0), width)


# ---- WMS parameters -------------------------------------------------------------------------------
def test_getmap_params_exact_template():
    f = R.MapFrame(bbox=(-109.0, 34.0, -103.0, 35.0), width=768, height=155)
    p = R.getmap_params("nm_geology", f)
    assert list(p) == ["SERVICE", "VERSION", "REQUEST", "LAYERS", "STYLES", "CRS", "BBOX", "WIDTH", "HEIGHT",
                       "FORMAT", "TRANSPARENT"]
    assert p == {"SERVICE": "WMS", "VERSION": "1.3.0", "REQUEST": "GetMap", "LAYERS": "nm_geology", "STYLES": "",
                 "CRS": "EPSG:4326", "BBOX": "34.0,-109.0,35.0,-103.0", "WIDTH": "768", "HEIGHT": "155",
                 "FORMAT": "image/png", "TRANSPARENT": "true"}


def test_legend_params_exact_template():
    assert R.legend_params("nm_geology") == {
        "SERVICE": "WMS", "VERSION": "1.3.0", "REQUEST": "GetLegendGraphic", "LAYER": "nm_geology",
        "FORMAT": "image/png", "SLD_VERSION": "1.1.0", "STYLE": "default"}


# ---- decoding -------------------------------------------------------------------------------------
def test_decode_png_checks_size_and_format():
    img = R.decode_png(png(30, 20), expected_size=(30, 20))
    assert img.mode == "RGBA" and img.size == (30, 20)
    with pytest.raises(EnviroDataError) as e:
        R.decode_png(png(30, 21), expected_size=(30, 20))
    assert e.value.code == "upstream_error" and e.value.details["returned"] == [30, 21]
    with pytest.raises(EnviroDataError) as e:
        R.decode_png(b"<html>oops</html>")
    assert e.value.code == "upstream_error"
    buf = io.BytesIO()
    Image.new("RGB", (4, 4)).save(buf, format="JPEG")
    with pytest.raises(EnviroDataError):
        R.decode_png(buf.getvalue())
    with pytest.raises(EnviroDataError):
        R.decode_png(R.PNG_MAGIC + b"\x00" * 40)


def test_decode_refuses_oversized_header_before_decoding():
    big = png(5000, 5000, fill=0, mode="1")  # compresses to a few KB
    assert len(big) < 100_000
    with pytest.raises(EnviroDataError) as e:
        R.decode_png(big, max_pixels=1000 * 1000, what="legend image")
    assert e.value.code == "upstream_error" and "too large" in e.value.message


def test_palette_png_with_transparency_is_blank():
    img = Image.new("P", (8, 8), 0)
    img.info["transparency"] = 0
    buf = io.BytesIO()
    img.save(buf, format="PNG", transparency=0)
    assert R.is_blank(R.decode_png(buf.getvalue()))
    assert not R.is_blank(R.decode_png(png(8, 8, rect=(0, 0, 1, 1))))


# ---- compositing ------------------------------------------------------------------------------------
def test_composite_first_layer_at_bottom_on_white():
    bottom = R.decode_png(png(10, 10, rect=(0, 0, 6, 10), rect_fill=(255, 0, 0, 255)))
    top = R.decode_png(png(10, 10, rect=(4, 0, 10, 5), rect_fill=(0, 0, 255, 255)))
    out = R.composite([bottom, top], (10, 10)).convert("RGB")
    assert out.getpixel((5, 2)) == (0, 0, 255)  # overlap: the second layer wins
    assert out.getpixel((1, 8)) == (255, 0, 0)
    assert out.getpixel((8, 8)) == (255, 255, 255)  # opaque white background


def test_outline_draws_every_part():
    bbox = (0.0, 0.0, 10.0, 10.0)
    geom = MultiPolygon([box(1, 1, 3, 3), box(6, 6, 9, 9)])
    img = R.composite([], (100, 100))
    R.draw_outline(img, geom, bbox)
    px = img.convert("RGB")
    assert px.getpixel((10, 80)) == R.AOI_COLOR[:3]  # lon 1, lat 2: left edge of part 1
    assert px.getpixel((60, 25)) == R.AOI_COLOR[:3]  # lon 6, lat 7.5: left edge of part 2
    assert px.getpixel((20, 80)) == (255, 255, 255)  # inside part 1
    assert px.getpixel((50, 50)) == (255, 255, 255)  # between the parts


# ---- legends and byte cap -------------------------------------------------------------------------
def test_legend_cap_crops_tall_images():
    img = R.decode_png(png(70, 2662), max_pixels=R.MAX_LEGEND_DECODE_PIXELS)
    capped, truncated = R.cap_legend(img)
    assert truncated and capped.size == (70, R.MAX_LEGEND_PX)
    small, t2 = R.cap_legend(R.decode_png(png(76, 20)))
    assert not t2 and small.size == (76, 20)


def test_encode_map_palette_fallback_and_too_large():
    img = noise(300, 300)
    full, reduced = R.encode_map(img)
    assert not reduced and full.startswith(R.PNG_MAGIC)
    pal, reduced = R.encode_map(img, max_bytes=len(full) - 1)
    assert reduced and len(pal) < len(full)
    with Image.open(io.BytesIO(pal)) as im:
        assert im.size == (300, 300)
    with pytest.raises(EnviroDataError) as e:
        R.encode_map(img, max_bytes=1000)
    assert e.value.code == "too_large"


def test_invisible_list_is_static():
    assert R.INVISIBLE_LAYERS == ("nm_counties_counties", "roads_interstate_highways")
    assert R.NO_VISIBLE_NOTE == "no visible features in view (may be empty or unstyled)"
