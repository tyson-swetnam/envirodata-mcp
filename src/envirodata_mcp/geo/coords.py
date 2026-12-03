"""Local parsing of coordinate text in DD, DDM and DMS forms (used by geocode_place).

Examples accepted: ``35.0844, -106.6504`` · ``35.0844 N 106.6504 W`` ·
``35°05.064'N 106°39.024'W`` · ``35 5 3.8 N, 106 39 1.4 W`` · ``N35°5'3.8" W106°39'1.4"``.
Without hemisphere letters, text is read as ``lat, lon`` (the usual written order) unless
the values only make sense the other way round (for example ``-106.65, 35.08``).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_ALLOWED = re.compile(r"^[\s0-9.,;:+\-NSEWnsew°º'′’\"″”]*$")
_TOKEN = re.compile(r"[-+]?\d+(?:\.\d+)?|[NSEWnsew]")
_SYMBOLS = re.compile(r"[°º'′’\"″”]")


@dataclass
class ParsedPoint:
    lon: float
    lat: float
    format: str  # DD | DDM | DMS
    order: str  # explanation of the axis order used


def _combine(parts: list[float]) -> float | None:
    if not parts:
        return None
    deg = parts[0]
    sign = -1.0 if deg < 0 or (deg == 0 and str(deg).startswith("-")) else 1.0
    total = abs(deg)
    if len(parts) >= 2:
        m = parts[1]
        if m < 0 or m >= 60 or deg != int(deg):
            return None
        total += m / 60.0
    if len(parts) == 3:
        s = parts[2]
        if s < 0 or s >= 60 or parts[1] != int(parts[1]):
            return None
        total += s / 3600.0
    return sign * total


def parse_coordinates(text: str) -> ParsedPoint | None:
    """Return a ParsedPoint if ``text`` is a coordinate pair, else None."""
    if not text or len(text) > 100 or not _ALLOWED.match(text):
        return None
    cleaned = _SYMBOLS.sub(" ", text)
    tokens = _TOKEN.findall(cleaned)
    nums = [t for t in tokens if t[0] not in "NSEWnsew"]
    letters = [t.upper() for t in tokens if t[0] in "NSEWnsew"]
    if len(nums) not in (2, 4, 6) or len(letters) not in (0, 2):
        return None
    # Group numbers per coordinate. With letters, use their positions to split.
    groups: list[list[float]] = []
    hemis: list[str | None] = []
    if letters:
        cur: list[float] = []
        pending_letter: str | None = None
        for t in tokens:
            if t[0] in "NSEWnsew":
                if cur:
                    groups.append(cur)
                    hemis.append(t.upper())
                    cur = []
                else:
                    pending_letter = t.upper()
            else:
                if pending_letter is not None and cur == [] and len(groups) == len(hemis):
                    hemis.append(pending_letter)
                    pending_letter = None
                cur.append(float(t))
        if cur:
            groups.append(cur)
        if len(groups) != 2 or len(hemis) != 2:
            return None
    else:
        per = len(nums) // 2
        vals = [float(n) for n in nums]
        groups = [vals[:per], vals[per:]]
        hemis = [None, None]
    if len(groups[0]) != len(groups[1]) or len(groups[0]) not in (1, 2, 3):
        return None
    fmt = {1: "DD", 2: "DDM", 3: "DMS"}[len(groups[0])]
    a, b = _combine(groups[0]), _combine(groups[1])
    if a is None or b is None:
        return None
    if letters:
        coords: dict[str, float] = {}
        for val, h in zip((a, b), hemis, strict=True):
            if h is None:
                return None
            if val < 0:
                return None  # a sign and a hemisphere letter together are ambiguous
            if h in "NS":
                coords["lat"] = val if h == "N" else -val
            else:
                coords["lon"] = val if h == "E" else -val
        if set(coords) != {"lat", "lon"}:
            return None
        lat, lon = coords["lat"], coords["lon"]
        order = "hemisphere letters"
    elif -109.5 <= a <= -102.5 and 31.0 <= b <= 37.5:
        lon, lat = a, b
        order = "read as lon, lat (the values only fit New Mexico that way)"
    elif -90 <= a <= 90:
        lat, lon = a, b
        order = "read as lat, lon (the usual written order)"
    else:
        lon, lat = a, b
        order = "read as lon, lat (the first value is out of latitude range)"
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return None
    return ParsedPoint(lon=lon, lat=lat, format=fmt, order=order)
