"""Feature geometry from ``POST /ogc/geometry/{table}`` (design §9.1 query_features, §10.1).

Verified shape (eval addendum #11): ``{"features": [{"id": <int>, "geometry": <GeoJSON
geometry>}]}`` in EPSG:4326 lon/lat with 7 decimals; polygon layers return MultiPolygon and
``id`` equals the attribute row ``id``.

**Fails closed.** Every geometry must be a GeoJSON geometry object (Point, MultiPoint,
LineString, MultiLineString, Polygon or MultiPolygon) whose positions are finite lon/lat
numbers (|x| <= 180, |y| <= 90) and whose bbox lies near New Mexico (the NM envelope plus
``NEAR_NM_MARGIN_DEG``). Anything else is ``upstream_error`` ("geometry format not as
expected"). EPSG:3857 metres, swapped axes and WKT strings all fail this test; nothing is
ever reprojected or parsed as WKT on a guess.

**Size guard.** Vertices are counted while the coordinates are walked, before any shapely
object is built: past ``MAX_TOTAL_VERTICES`` in one call the response is refused
(``too_large``); a single feature past ``MAX_FEATURE_VERTICES`` keeps only its count and bbox
(no area, and it cannot be returned in full).

**Modes.**
- ``summary``: ``{bbox, area_km2, vertex_count}`` per feature. ``bbox`` is rounded outward to
  5 decimals. ``area_km2`` is geodesic (WGS84, ``pyproj.Geod``) for Polygon/MultiPolygon and
  ``null`` for points and lines, which have no area. ``vertex_count`` counts the positions in
  the site's GeoJSON coordinates (closing ring positions included).
- ``full``: GeoJSON geometries within ``FULL_VERTEX_BUDGET`` vertices for the whole page. If
  the page is over budget, every geometry is projected to its own azimuthal-equidistant CRS
  (metres) and simplified with ``preserve_topology=True`` at increasing tolerances until the
  total fits. Topology is preserved within each geometry (no self-intersections, no collapsed
  rings), not between neighbouring features. Coordinates are rounded to 5 decimals (~1 m).
  If even the largest tolerance does not fit, ``fit_full`` returns None and the caller falls
  back to ``summary``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np
import shapely
from shapely.errors import ShapelyError
from shapely.geometry import MultiLineString, MultiPoint, MultiPolygon, mapping, shape
from shapely.geometry.base import BaseGeometry

from ..client.errors import EnviroDataError
from .aoi import geodesic_area_km2
from .axis import NM_ENVELOPE
from .buffer import local_transformers, to_local, to_lonlat

GEOMETRY_TEMPLATE = "/ogc/geometry/{table}"
FORMAT_MESSAGE = "geometry format not as expected"
MAX_BATCH_IDS = 1000  # design §9.1: POST {ids} in batches of <= 1000
MAX_FEATURE_VERTICES = 200_000
MAX_TOTAL_VERTICES = 1_000_000
FULL_VERTEX_BUDGET = 5_000
FULL_DECIMALS = 5
BBOX_DECIMALS = 5
# A feature's bbox must intersect the NM envelope grown by this margin. Generous on purpose:
# features such as HUC basins legitimately extend into neighbouring states.
NEAR_NM_MARGIN_DEG = 5.0
TOLERANCES_M = (1, 2, 5, 10, 20, 50, 100, 200, 500, 1_000, 2_000, 5_000, 10_000)

_DEPTH = {"Point": 0, "MultiPoint": 1, "LineString": 1, "MultiLineString": 2, "Polygon": 2,
          "MultiPolygon": 3}
_POLYGONAL = frozenset({"Polygon", "MultiPolygon"})


def format_error() -> EnviroDataError:
    return EnviroDataError("upstream_error", FORMAT_MESSAGE, endpoint_template=GEOMETRY_TEMPLATE)


def batches(ids: list[Any], size: int = MAX_BATCH_IDS) -> list[list[Any]]:
    """Split ``ids`` into consecutive batches of at most ``size`` ids."""
    if size < 1:
        raise ValueError("batch size must be positive")
    return [ids[i:i + size] for i in range(0, len(ids), size)]


def batch_count(n_ids: int) -> int:
    return math.ceil(n_ids / MAX_BATCH_IDS) if n_ids > 0 else 0


def id_key(v: Any) -> int | str | None:
    """Match key for a row ``id`` and a geometry ``id``: ints, and digit strings as ints."""
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str) and v:
        s = v.strip()
        if s.isdigit() and len(s) <= 18:
            return int(s)
        return s if len(s) <= 120 else None
    return None


@dataclass
class ParsedGeometry:
    type: str
    coordinates: Any  # validated 2-D coordinates; None when the feature is oversized
    vertex_count: int
    bbox: tuple[float, float, float, float] | None
    oversized: bool = False

    @property
    def polygonal(self) -> bool:
        return self.type in _POLYGONAL

    def shapely(self) -> BaseGeometry:
        if self.coordinates is None:  # pragma: no cover - guarded by callers
            raise format_error()
        try:
            return shape({"type": self.type, "coordinates": self.coordinates})
        except (ValueError, TypeError, ShapelyError):
            raise format_error() from None


@dataclass
class _Walk:
    count: int = 0
    total: list[int] = field(default_factory=lambda: [0])
    minx: float = math.inf
    miny: float = math.inf
    maxx: float = -math.inf
    maxy: float = -math.inf
    keep: bool = True


def _position(pos: Any, w: _Walk) -> list[float] | None:
    if not isinstance(pos, list) or not 2 <= len(pos) <= 3:
        raise format_error()
    x, y = pos[0], pos[1]
    for v in pos:
        if isinstance(v, bool) or not isinstance(v, int | float) or not math.isfinite(v):
            raise format_error()
    if not (-180.0 <= x <= 180.0 and -90.0 <= y <= 90.0):
        raise format_error()
    w.count += 1
    w.total[0] += 1
    if w.total[0] > MAX_TOTAL_VERTICES:
        raise EnviroDataError("too_large", "the geometry response has too many vertices to process",
                              endpoint_template=GEOMETRY_TEMPLATE,
                              hint="use a smaller limit, geometry=\"none\", or download_layer for full geometry")
    if w.count > MAX_FEATURE_VERTICES:
        w.keep = False
    w.minx, w.maxx = min(w.minx, x), max(w.maxx, x)
    w.miny, w.maxy = min(w.miny, y), max(w.maxy, y)
    return [float(x), float(y)] if w.keep else None


def _walk(coords: Any, depth: int, gtype: str, w: _Walk) -> Any:
    if depth == 0:
        return _position(coords, w)
    if not isinstance(coords, list):
        raise format_error()
    out = [_walk(c, depth - 1, gtype, w) for c in coords]
    # Minimum sizes: a LineString needs 2 positions, a polygon ring 4.
    if depth == 1 and gtype in ("LineString", "MultiLineString") and len(coords) < 2:
        raise format_error()
    if depth == 1 and gtype in _POLYGONAL and len(coords) < 4:
        raise format_error()
    if depth == 2 and gtype == "Polygon" and not coords:
        raise format_error()
    return out if w.keep else None


def _near_nm(bbox: tuple[float, float, float, float]) -> bool:
    e, m = NM_ENVELOPE, NEAR_NM_MARGIN_DEG
    minx, miny, maxx, maxy = bbox
    return not (maxx < e[0] - m or minx > e[2] + m or maxy < e[1] - m or miny > e[3] + m)


def parse_geometry(obj: Any, total: list[int] | None = None) -> ParsedGeometry:
    """Validate one GeoJSON geometry object (fail closed). ``total`` counts across a call."""
    if not isinstance(obj, dict):
        raise format_error()  # WKT strings, lists, numbers ...
    gtype = obj.get("type")
    if not isinstance(gtype, str) or gtype not in _DEPTH or "coordinates" not in obj:
        raise format_error()
    w = _Walk(total=total if total is not None else [0])
    coords = _walk(obj["coordinates"], _DEPTH[gtype], gtype, w)
    if w.count == 0:
        if gtype == "Point":
            raise format_error()
        return ParsedGeometry(gtype, [], 0, None)
    bbox = (w.minx, w.miny, w.maxx, w.maxy)
    if not _near_nm(bbox):
        raise format_error()
    return ParsedGeometry(gtype, coords if w.keep else None, w.count, bbox, oversized=not w.keep)


def parse_geometry_response(payload: Any, wanted: set[Any], out: dict[Any, ParsedGeometry | None],
                            total: list[int]) -> None:
    """Parse one ``/ogc/geometry`` response into ``out`` (keyed by ``id_key``).

    Ids that were not requested are ignored; an explicit ``null`` geometry is recorded as
    None (no geometry), the same as an id missing from the response.
    """
    feats = payload.get("features") if isinstance(payload, dict) else None
    if not isinstance(feats, list):
        raise format_error()
    for f in feats:
        if not isinstance(f, dict):
            raise format_error()
        key = id_key(f.get("id"))
        if key is None:
            raise format_error()
        if key not in wanted or key in out:
            continue
        g = f.get("geometry")
        out[key] = None if g is None else parse_geometry(g, total)


def _round_out(v: float, up: bool) -> float:
    s = 10 ** BBOX_DECIMALS
    return (math.ceil(v * s) if up else math.floor(v * s)) / s


def summarize(pg: ParsedGeometry) -> dict[str, Any]:
    """``{bbox, area_km2, vertex_count}``; area is geodesic for polygons, null otherwise."""
    bbox = None
    if pg.bbox is not None:
        minx, miny, maxx, maxy = pg.bbox
        bbox = [_round_out(minx, False), _round_out(miny, False), _round_out(maxx, True), _round_out(maxy, True)]
    area = None
    if pg.polygonal and not pg.oversized:
        area = round(geodesic_area_km2(pg.shapely()), 4) if pg.vertex_count else 0.0
    return {"bbox": bbox, "area_km2": area, "vertex_count": pg.vertex_count}


def _round_coords(c: Any, nd: int) -> Any:
    if isinstance(c, (list, tuple)):
        if c and isinstance(c[0], (int, float)):
            return [round(float(v), nd) for v in c[:2]]
        return [_round_coords(x, nd) for x in c]
    return c


def count_vertices(obj: Any) -> int:
    """Positions in a GeoJSON geometry object (or 0)."""
    def walk(c: Any) -> int:
        if isinstance(c, list):
            if c and isinstance(c[0], (int, float)) and not isinstance(c[0], bool):
                return 1
            return sum(walk(x) for x in c)
        return 0

    return walk(obj.get("coordinates")) if isinstance(obj, dict) else 0


_MULTI = {"Point": MultiPoint, "LineString": MultiLineString, "Polygon": MultiPolygon}


def _geojson(geom: BaseGeometry, nd: int, gtype: str) -> dict[str, Any]:
    """Rounded GeoJSON of ``geom``, keeping the site's type (simplify may turn a one-part
    MultiPolygon into a Polygon)."""
    rounded = shapely.transform(geom, lambda a: np.round(a, nd))
    if gtype.startswith("Multi") and rounded.geom_type in _MULTI and gtype == "Multi" + rounded.geom_type:
        rounded = _MULTI[rounded.geom_type]([rounded])
    m = mapping(rounded)
    return {"type": m["type"], "coordinates": _round_coords(m["coordinates"], nd)}


@dataclass
class FullFit:
    geometries: list[dict[str, Any] | None]
    vertex_count: int
    simplified: bool
    tolerance_m: float | None


def fit_full(parsed: list[ParsedGeometry | None], budget: int = FULL_VERTEX_BUDGET,
             tolerances: tuple[float, ...] = TOLERANCES_M) -> FullFit | None:
    """GeoJSON geometries for a page within ``budget`` vertices in total, or None."""
    if any(p is not None and p.oversized for p in parsed):
        return None
    total = sum(p.vertex_count for p in parsed if p is not None)
    if total <= budget:
        geoms = [None if p is None else {"type": p.type, "coordinates": _round_coords(p.coordinates, FULL_DECIMALS)}
                 for p in parsed]
        return FullFit(geoms, total, False, None)
    # Project each geometry once to metres; simplify there at increasing tolerance.
    projected: list[tuple[BaseGeometry, Any] | None] = []
    for p in parsed:
        if p is None or p.vertex_count == 0:
            projected.append(None)
            continue
        g = p.shapely()
        fwd, inv = local_transformers(g)
        projected.append((to_local(g, fwd), inv))
    for tol in tolerances:
        simp = [None if pr is None else pr[0].simplify(tol, preserve_topology=True) for pr in projected]
        n = sum(int(shapely.get_num_coordinates(s)) for s in simp if s is not None)
        if n > budget:
            continue
        geoms: list[dict[str, Any] | None] = []
        for p, pr, s in zip(parsed, projected, simp, strict=True):
            if p is None:
                geoms.append(None)
            elif pr is None or s is None:  # empty geometry
                geoms.append({"type": p.type, "coordinates": []})
            else:
                geoms.append(_geojson(to_lonlat(s, pr[1]), FULL_DECIMALS, p.type))
        return FullFit(geoms, n, True, float(tol))
    return None
