"""Encoding AOIs for ``/ogc/attributes`` (design §3.4; verified facts in eval addendum #4, #5).

- A ``bbox`` AOI uses ``bbox=minLon,minLat,maxLon,maxLat``.
- Any other AOI uses ``aoi_coordinates``: a **single** JSON ring ``[[lon,lat],...]``. Nested
  rings make the server silently ignore the AOI, so holes are dropped (superset, warning)
  and rings are validated locally before sending.
- The whole request line must fit within 4,000 bytes (gunicorn's limit is 4,094). Rings
  that do not fit are simplified with Douglas-Peucker in metres at increasing tolerance and
  then buffered outward by the tolerance, so the query area is a superset of the AOI.
- Multi-part AOIs queried part by part encode each part on its own (``part=``), with the same
  rules; ``combine_encodings`` summarizes them for the result's ``aoi`` object.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from shapely.geometry import Polygon

from ..client.errors import REQUEST_LINE_HINT, EnviroDataError
from ..client.http import request_line_length
from .aoi import PreparedAOI
from .buffer import local_transformers, to_local, to_lonlat

REQUEST_LINE_BUDGET = 4000  # bytes; local choice under gunicorn's verified 4,094
DECIMALS = 6
# Rounding to 6 decimals moves a vertex by < 0.1 m; this slack keeps the superset property.
ROUNDING_SLACK_M = 0.5
TOLERANCES_M = (1, 2, 5, 10, 20, 50, 100, 200, 500, 1_000, 2_000, 5_000, 10_000, 20_000, 50_000)


@dataclass
class EncodedAOI:
    params: dict[str, str]
    simplified: bool = False
    tolerance_m: float | None = None
    superset: bool = False
    holes_dropped: int = 0
    ring: list[list[float]] | None = None
    warnings: list[str] = field(default_factory=list)


def validate_ring(ring: Any) -> None:
    """A single closed ring of >= 4 finite lon/lat positions; never nested."""
    if not isinstance(ring, list) or len(ring) < 4:
        raise EnviroDataError("invalid_input", "AOI ring must have at least 4 positions")
    for pos in ring:
        if (
            not isinstance(pos, list)
            or len(pos) != 2
            or not all(isinstance(v, int | float) and not isinstance(v, bool) for v in pos)
        ):
            raise EnviroDataError("invalid_input", "AOI ring must be a single list of [lon, lat] positions")
        lon, lat = pos
        if not (math.isfinite(lon) and math.isfinite(lat)) or not (-180 <= lon <= 180 and -90 <= lat <= 90):
            raise EnviroDataError("invalid_input", "AOI ring position out of range")
    if ring[0] != ring[-1]:
        raise EnviroDataError("invalid_input", "AOI ring is not closed")


def ring_of(poly: Polygon) -> list[list[float]]:
    coords = [[round(x, DECIMALS), round(y, DECIMALS)] for x, y in poly.exterior.coords]
    # Drop consecutive duplicates introduced by rounding.
    out: list[list[float]] = []
    for c in coords:
        if not out or out[-1] != c:
            out.append(c)
    if out[0] != out[-1]:
        out.append(list(out[0]))
    return out


def ring_json(ring: list[list[float]]) -> str:
    return json.dumps(ring, separators=(",", ":"))


def simplify_superset(poly: Polygon, tolerance_m: float) -> Polygon:
    """Douglas-Peucker in metres, then an outward mitre buffer by the tolerance (+ slack).

    Every original point lies within ``tolerance_m`` of the simplified boundary, so the
    buffered polygon contains the original. A mitre join (bevelled at 5x) contains the
    round buffer and adds almost no vertices. Holes are dropped (superset).
    """
    fwd, inv = local_transformers(poly)
    local = to_local(Polygon(poly.exterior), fwd)
    simp = local.simplify(tolerance_m, preserve_topology=True)
    grown = simp.buffer(tolerance_m + ROUNDING_SLACK_M, join_style="mitre", mitre_limit=5.0)
    if grown.geom_type == "MultiPolygon":  # pragma: no cover - defensive
        grown = max(grown.geoms, key=lambda g: g.area)
    out = to_lonlat(Polygon(grown.exterior), inv)
    assert isinstance(out, Polygon)
    return out


def encode_for_attributes(
    prepared: PreparedAOI,
    *,
    path: str,
    other_params: Mapping[str, Any] | None = None,
    budget_bytes: int = REQUEST_LINE_BUDGET,
    part: int = 0,
) -> EncodedAOI:
    """Return the AOI query parameters that fit the request-line budget.

    ``part`` selects one of ``prepared.query_polygons`` (the AOI, its hull, or one part).
    """
    base = dict(other_params or {})
    if prepared.kind == "bbox" and prepared.bbox is not None and prepared.method == "single":
        minx, miny, maxx, maxy = prepared.bbox
        params = {"bbox": f"{minx:.6f},{miny:.6f},{maxx:.6f},{maxy:.6f}"}
        if request_line_length("GET", path, {**base, **params}) > budget_bytes:
            raise EnviroDataError("too_large", "the request is too long for the site", hint=REQUEST_LINE_HINT)
        return EncodedAOI(params=params)

    poly = prepared.query_polygons[part]
    enc = EncodedAOI(params={})
    if poly.interiors:
        enc.holes_dropped = len(poly.interiors)
        enc.superset = True
        enc.warnings.append(
            f"{enc.holes_dropped} hole(s) in the AOI were dropped (the site accepts a single outer ring "
            "only), so results may include features inside the holes"
        )
    ring = ring_of(poly)
    validate_ring(ring)
    params = {"aoi_coordinates": ring_json(ring)}
    if request_line_length("GET", path, {**base, **params}) <= budget_bytes:
        enc.params = params
        enc.ring = ring
        return enc

    for tol in TOLERANCES_M:
        simp = simplify_superset(poly, float(tol))
        ring = ring_of(simp)
        validate_ring(ring)
        params = {"aoi_coordinates": ring_json(ring)}
        if request_line_length("GET", path, {**base, **params}) <= budget_bytes:
            enc.params = params
            enc.ring = ring
            enc.simplified = True
            enc.superset = True
            enc.tolerance_m = float(tol)
            enc.warnings.append(
                f"the AOI was simplified (tolerance {tol} m) and expanded by the same distance to fit the "
                "site's URL limit; results are a superset of the AOI"
            )
            return enc
    raise EnviroDataError("too_large", "the AOI is too complex to send to the site", hint=REQUEST_LINE_HINT)


def encode_parts(
    prepared: PreparedAOI, *, path: str, other_params: Mapping[str, Any] | None = None,
) -> list[EncodedAOI]:
    """One encoding per query polygon (a single one unless the AOI is queried per part)."""
    return [encode_for_attributes(prepared, path=path, other_params=other_params, part=i)
            for i in range(prepared.query_parts)]


def combine_encodings(encs: list[EncodedAOI]) -> EncodedAOI:
    """Summarize several part encodings: superset/simplified if any part is, largest tolerance,
    total holes dropped, and one warning of each kind."""
    if len(encs) == 1:
        return encs[0]
    out = EncodedAOI(params={})
    out.superset = any(e.superset for e in encs)
    out.simplified = any(e.simplified for e in encs)
    tols = [e.tolerance_m for e in encs if e.tolerance_m is not None]
    out.tolerance_m = max(tols) if tols else None
    out.holes_dropped = sum(e.holes_dropped for e in encs)
    if out.holes_dropped:
        out.warnings.append(
            f"{out.holes_dropped} hole(s) in the AOI parts were dropped (the site accepts a single outer ring "
            "only), so results may include features inside the holes"
        )
    n_simpl = sum(1 for e in encs if e.simplified)
    if n_simpl:
        out.warnings.append(
            f"{n_simpl} of {len(encs)} AOI parts were simplified (tolerance up to {out.tolerance_m:g} m) and "
            "expanded by the same distance to fit the site's URL limit; results are a superset of the AOI"
        )
    return out


def ring_polygon(ring: list[list[float]]) -> Polygon:
    return Polygon([(x, y) for x, y in ring])
