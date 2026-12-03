"""WMS GetMap compositing with Pillow for ``render_map`` (design §9.1 render_map, §10.1, §11.1).

Pure helpers, no I/O: the map frame (padded AOI bounds and the aspect-correct image size),
the exact WMS 1.3.0 GetMap / GetLegendGraphic parameters (eval §4.2), guarded PNG decoding,
compositing, the AOI outline, legend capping and PNG encoding.

- Frame: the AOI bounds plus ``PAD_FRACTION`` (5%) of each side's extent, so the outline is
  visible. ``HEIGHT = round(WIDTH × Δlat / (Δlon × cos(mid_lat)))``, clamped to 64–2048; a
  clamped height reduces the width to keep the aspect. When even that leaves a side outside
  64–2048 px (extremely thin AOIs), the extent is widened around its centre instead, so the
  image is never distorted.
- The bbox is validated locally: the site answers an inverted bbox with an HTML 500 (eval 12c).
- Compositing: layers in the order given, the first at the bottom, on an opaque white
  background (no basemap); the AOI outline on top in a fixed colour, 2 px.
- Invisible layers: a static list of layers whose default SLD uses 0 opacity (eval §4.2, 12b).
  Any other fully transparent image is "no visible features": pixels alone cannot tell an
  empty view from an unstyled layer.
"""

from __future__ import annotations

import io
import math
import warnings
from dataclasses import dataclass

from PIL import Image, ImageDraw, UnidentifiedImageError
from shapely.geometry import MultiPolygon, Polygon

from .client.errors import EnviroDataError
from .geo.axis import to_wms130_bbox

WMS = "/ogc/wms/{table}"
MIN_PX = 64
MAX_PX = 2048
DEFAULT_WIDTH = 768
MAX_LAYERS = 5
# Extent cap for maps (design §10.1). One GetMap costs the site the same at any extent, so the
# 25,000 km² query cap does not apply; this only keeps requests near New Mexico (the state is
# about 315,000 km² and its envelope about 350,000 km²). Vertex and part caps still apply.
MAX_RENDER_AOI_KM2 = 1_000_000
PAD_FRACTION = 0.05
BBOX_DECIMALS = 7
# Layers observed to render fully transparent in the server's default style (eval §4.2, 12b).
INVISIBLE_LAYERS: tuple[str, ...] = ("nm_counties_counties", "roads_interstate_highways")
NO_VISIBLE_NOTE = "no visible features in view (may be empty or unstyled)"
INVISIBLE_NOTE = (
    "drawn with 0 opacity in the server's default style, so these layers never show in the map image"
)
INVISIBLE_LEGEND_NOTE = (
    "this layer is invisible in the map image; the legend swatch the server returns does not appear in the map"
)
AOI_COLOR = (230, 0, 126, 255)  # magenta; fixed
AOI_COLOR_NAME = "magenta"
AOI_LINE_PX = 2
BACKGROUND = (255, 255, 255, 255)
# Legend images can be very tall (nm_geology: 70x2662, eval 12d): cropped to this size.
MAX_LEGEND_PX = 1024
# Decoding guards (checked from the PNG header, before any pixel data is decoded).
MAX_LEGEND_DECODE_PIXELS = 4096 * 4096
# Total PNG bytes returned as image content (map + legends), before base64.
MAX_IMAGE_BYTES = 4 * 1024 * 1024
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
IMAGE_NOTE = (
    "Colours are the site's default server styles, NOT the web map's; no basemap. Layers are drawn in the "
    "order given, the first at the bottom, on a white background; the AOI outline is drawn on top in "
    f"{AOI_COLOR_NAME}. The image is in lon/lat (EPSG:4326) with an aspect corrected for latitude."
)

Bbox = tuple[float, float, float, float]


@dataclass(frozen=True)
class MapFrame:
    bbox: Bbox  # [minLon, minLat, maxLon, maxLat] of the image
    width: int
    height: int
    widened: bool = False  # the extent was widened to keep the aspect within the pixel limits


def validate_bbox(bbox: Bbox) -> None:
    """Finite, inside lon/lat ranges, min < max and not degenerate (the site gives HTML 500 otherwise)."""
    minlon, minlat, maxlon, maxlat = bbox
    if not all(math.isfinite(v) for v in bbox):
        raise EnviroDataError("invalid_input", "the map bbox must be finite")
    if not (-180.0 <= minlon <= 180.0 and -180.0 <= maxlon <= 180.0 and -90.0 <= minlat <= 90.0
            and -90.0 <= maxlat <= 90.0):
        raise EnviroDataError("invalid_input", "the map bbox is out of range (lon -180..180, lat -90..90)")
    if not (maxlon - minlon > 1e-7 and maxlat - minlat > 1e-7):
        raise EnviroDataError("invalid_input", "the map bbox must have min < max on both axes")


def padded_bounds(bounds: Bbox, fraction: float = PAD_FRACTION) -> Bbox:
    """The AOI bounds plus ``fraction`` of each extent on every side, clamped to lon/lat ranges."""
    minlon, minlat, maxlon, maxlat = bounds
    px = (maxlon - minlon) * fraction
    py = (maxlat - minlat) * fraction
    return (max(-180.0, minlon - px), max(-90.0, minlat - py), min(180.0, maxlon + px), min(90.0, maxlat + py))


def _cos_mid(minlat: float, maxlat: float) -> float:
    return max(math.cos(math.radians((minlat + maxlat) / 2.0)), 0.01)


def _ratio(bbox: Bbox) -> float:
    """Height / width of an undistorted image of ``bbox``."""
    minlon, minlat, maxlon, maxlat = bbox
    return (maxlat - minlat) / ((maxlon - minlon) * _cos_mid(minlat, maxlat))


def image_size(bbox: Bbox, width: int) -> tuple[int, int]:
    """``HEIGHT = round(WIDTH × Δlat / (Δlon × cos(mid_lat)))`` clamped to 64–2048; a height
    clamped at 2048 reduces the width so the aspect is kept (the width may then fall below 64,
    which :func:`map_frame` resolves by widening the extent)."""
    ratio = _ratio(bbox)
    h = round(width * ratio)
    w = width
    if h > MAX_PX:
        h = MAX_PX
        w = round(MAX_PX / ratio)
    elif h < MIN_PX:
        h = MIN_PX
    return w, h


def map_frame(aoi_bounds: Bbox, width: int) -> MapFrame:
    """The image extent and size for an AOI: padded bounds, validated, aspect-correct size."""
    if not (MIN_PX <= width <= MAX_PX):
        raise EnviroDataError("invalid_input", f"width must be between {MIN_PX} and {MAX_PX} pixels")
    validate_bbox(aoi_bounds)
    bbox = padded_bounds(aoi_bounds)
    validate_bbox(bbox)
    w, h = image_size(bbox, width)
    widened = w < MIN_PX or round(width * _ratio(bbox)) < MIN_PX
    if widened:
        # Even the clamped size cannot show this extent undistorted: widen it around its centre.
        w = max(w, MIN_PX)
        minlon, minlat, maxlon, maxlat = bbox
        c = _cos_mid(minlat, maxlat)
        target = h / w  # height / width of the final image
        if _ratio(bbox) > target:  # too tall: widen in longitude
            half = (maxlat - minlat) / (c * target) / 2.0
            mid = (minlon + maxlon) / 2.0
            bbox = (mid - half, minlat, mid + half, maxlat)
        else:  # too wide: widen in latitude
            half = target * (maxlon - minlon) * c / 2.0
            mid = (minlat + maxlat) / 2.0
            bbox = (minlon, mid - half, maxlon, mid + half)
        validate_bbox(bbox)
    bbox = tuple(round(v, BBOX_DECIMALS) for v in bbox)  # type: ignore[assignment]
    validate_bbox(bbox)
    return MapFrame(bbox=bbox, width=w, height=h, widened=widened)


def getmap_params(layer: str, frame: MapFrame) -> dict[str, str]:
    """Exactly the eval §4.2 GetMap template (BBOX in WMS 1.3.0 EPSG:4326 lat/lon order)."""
    return {
        "SERVICE": "WMS",
        "VERSION": "1.3.0",
        "REQUEST": "GetMap",
        "LAYERS": layer,
        "STYLES": "",
        "CRS": "EPSG:4326",
        "BBOX": to_wms130_bbox(frame.bbox),
        "WIDTH": str(frame.width),
        "HEIGHT": str(frame.height),
        "FORMAT": "image/png",
        "TRANSPARENT": "true",
    }


def legend_params(layer: str) -> dict[str, str]:
    """Exactly the eval §4.2 GetLegendGraphic template (the site needs SLD_VERSION)."""
    return {
        "SERVICE": "WMS",
        "VERSION": "1.3.0",
        "REQUEST": "GetLegendGraphic",
        "LAYER": layer,
        "FORMAT": "image/png",
        "SLD_VERSION": "1.1.0",
        "STYLE": "default",
    }


def decode_png(data: bytes, *, expected_size: tuple[int, int] | None = None,
               max_pixels: int = MAX_PX * MAX_PX, what: str = "map image") -> Image.Image:
    """Decode a PNG into RGBA, checking the header size before any pixel data is decoded.

    ``expected_size`` must match exactly (the size requested from the server); otherwise
    images over ``max_pixels`` are refused. Failures are ``upstream_error``.
    """
    if not data.startswith(PNG_MAGIC):
        raise EnviroDataError("upstream_error", f"the site did not return a PNG {what}")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            img = Image.open(io.BytesIO(data), formats=["PNG"])
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise EnviroDataError("upstream_error", f"the {what} is too large") from None
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError):
        raise EnviroDataError("upstream_error", f"the {what} could not be decoded") from None
    w, h = img.size
    if expected_size is not None and (w, h) != tuple(expected_size):
        raise EnviroDataError(
            "upstream_error", f"the {what} does not have the requested size",
            details={"requested": list(expected_size), "returned": [w, h]},
        )
    if w < 1 or h < 1 or w * h > max_pixels:
        raise EnviroDataError("upstream_error", f"the {what} is too large",
                              details={"returned": [w, h]})
    try:
        img.load()
        return img.convert("RGBA")
    except Exception:  # noqa: BLE001 - any decoder failure is an upstream problem
        raise EnviroDataError("upstream_error", f"the {what} could not be decoded") from None


def is_blank(img: Image.Image) -> bool:
    """True when every pixel is fully transparent."""
    return img.getchannel("A").getextrema()[1] == 0


def composite(layers: list[Image.Image], size: tuple[int, int]) -> Image.Image:
    """Draw ``layers`` in order (the first at the bottom) on an opaque white background."""
    base = Image.new("RGBA", size, BACKGROUND)
    for img in layers:
        base.alpha_composite(img if img.mode == "RGBA" else img.convert("RGBA"))
    return base


def draw_outline(img: Image.Image, geometry: Polygon | MultiPolygon, bbox: Bbox) -> None:
    """Draw every ring of every AOI part (lon/lat) onto ``img`` in the fixed outline colour."""
    minlon, minlat, maxlon, maxlat = bbox
    w, h = img.size
    sx = w / (maxlon - minlon)
    sy = h / (maxlat - minlat)
    draw = ImageDraw.Draw(img)
    for poly in getattr(geometry, "geoms", [geometry]):
        for ring in [poly.exterior, *poly.interiors]:
            pts = [((x - minlon) * sx, (maxlat - y) * sy) for x, y, *_ in ring.coords]
            if len(pts) >= 2:
                draw.line(pts, fill=AOI_COLOR, width=AOI_LINE_PX, joint="curve")


def cap_legend(img: Image.Image) -> tuple[Image.Image, bool]:
    """Crop a legend image to at most ``MAX_LEGEND_PX`` on each side (top-left kept)."""
    w, h = img.size
    if w <= MAX_LEGEND_PX and h <= MAX_LEGEND_PX:
        return img, False
    return img.crop((0, 0, min(w, MAX_LEGEND_PX), min(h, MAX_LEGEND_PX))), True


def encode_png(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def encode_map(img: Image.Image, max_bytes: int | None = None) -> tuple[bytes, bool]:
    """Encode the composite (opaque, so RGB). If it exceeds ``max_bytes`` (default
    ``MAX_IMAGE_BYTES``) it is reduced to a 256-colour palette; if that is still too big the
    call fails with ``too_large``. Returns ``(png, palette_reduced)``."""
    if max_bytes is None:
        max_bytes = MAX_IMAGE_BYTES
    rgb = img.convert("RGB")
    data = encode_png(rgb)
    if len(data) <= max_bytes:
        return data, False
    data = encode_png(rgb.quantize(colors=256))
    if len(data) <= max_bytes:
        return data, True
    raise EnviroDataError(
        "too_large", f"the map image is larger than {max_bytes // (1024 * 1024)} MB",
        hint="use a smaller width or fewer layers", details={"image_bytes": len(data), "limit": max_bytes},
    )
