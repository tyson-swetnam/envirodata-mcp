"""Axis order helpers (design §3.4). Every public input and output is lon,lat."""

from __future__ import annotations

import math
from collections.abc import Iterable

from ..client.errors import EnviroDataError

# NM envelope (lon, lat) and the warning margin.
NM_ENVELOPE = (-109.05, 31.33, -103.0, 37.0)
NM_MARGIN_DEG = 0.5
SWAP_HINT = "coordinates look like lat,lon; send lon,lat (GeoJSON order)"


def check_lonlat(lon: float, lat: float) -> None:
    if not (math.isfinite(lon) and math.isfinite(lat)):
        raise EnviroDataError("invalid_input", "coordinates must be finite numbers")
    if not (-180.0 <= lon <= 180.0 and -90.0 <= lat <= 90.0):
        raise EnviroDataError("invalid_input", "coordinates out of range (lon -180..180, lat -90..90)")


def looks_swapped(pairs: Iterable[tuple[float, float]]) -> bool:
    """True if every pair looks like (lat, lon) inside New Mexico."""
    seen = False
    for a, b in pairs:
        seen = True
        if not (31.0 <= a <= 37.5 and -109.5 <= b <= -102.5):
            return False
    return seen


def reject_swapped(pairs: Iterable[tuple[float, float]]) -> None:
    if looks_swapped(pairs):
        raise EnviroDataError("invalid_input", "coordinates appear to be in lat,lon order", hint=SWAP_HINT)


def outside_nm_warning(bounds: tuple[float, float, float, float]) -> str | None:
    minx, miny, maxx, maxy = bounds
    e = NM_ENVELOPE
    m = NM_MARGIN_DEG
    if maxx < e[0] - m or minx > e[2] + m or maxy < e[1] - m or miny > e[3] + m:
        return "the area is outside New Mexico; EnviroData-NM covers New Mexico only, so results may be empty"
    if minx < e[0] - m or maxx > e[2] + m or miny < e[1] - m or maxy > e[3] + m:
        return "part of the area is outside New Mexico; EnviroData-NM covers New Mexico only"
    return None


def to_wms130_bbox(bbox: tuple[float, float, float, float]) -> str:
    """lon/lat bbox -> WMS 1.3.0 EPSG:4326 order minLat,minLon,maxLat,maxLon (M1b render_map)."""
    minlon, minlat, maxlon, maxlat = bbox
    return f"{minlat},{minlon},{maxlat},{maxlon}"
