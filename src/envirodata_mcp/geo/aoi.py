"""AOI input models and local AOI preparation (design §3.4, §9.0).

M1a supports single-part AOIs: ``bbox``, ``geojson`` (Polygon / MultiPolygon / Feature /
FeatureCollection; points and lines need ``buffer_ft``), ``point`` and ``line``. Parts are
validated, made valid and unioned (union-or-fail; shapes are never dropped). A MultiPolygon
after the union is refused until M1b. ``file`` and ``project`` are refused in M1a.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

import shapely
from pydantic import BaseModel, ConfigDict, Field
from pyproj import Geod
from shapely.geometry import LineString, MultiPolygon, Point, Polygon, box, shape
from shapely.geometry.base import BaseGeometry

from ..client.errors import EnviroDataError
from .axis import check_lonlat, outside_nm_warning, reject_swapped
from .buffer import MAX_BUFFER_FT, MIN_BUFFER_FT, buffer_feet

MAX_VERTICES = 5000
MAX_PARTS = 10
DEFAULT_BUFFER_FT = 1000.0
_GEOD = Geod(ellps="WGS84")

BufferFt = Annotated[float, Field(ge=MIN_BUFFER_FT, le=MAX_BUFFER_FT, description="buffer distance in feet")]


class BboxAOI(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["bbox"]
    bbox: list[float] = Field(min_length=4, max_length=4, description="[minLon,minLat,maxLon,maxLat]")


class GeoJSONAOI(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["geojson"]
    geometry: dict[str, Any] = Field(
        description="GeoJSON Polygon/MultiPolygon/Feature/FeatureCollection; Point/LineString need buffer_ft"
    )
    buffer_ft: BufferFt | None = None


class PointAOI(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["point"]
    lon: float
    lat: float
    buffer_ft: BufferFt = DEFAULT_BUFFER_FT


class LineAOI(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["line"]
    coordinates: list[list[float]] = Field(min_length=2, max_length=MAX_VERTICES,
                                           description="[[lon,lat],...]")
    buffer_ft: BufferFt = DEFAULT_BUFFER_FT


class FileAOI(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["file"]
    path: str = Field(description="file inside ENVIRODATA_FILES_DIR (available from M1b)")
    layer: str | None = None


class ProjectAOI(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["project"]
    project_id: int = Field(description="project id (authenticated; available from M2)")


AOI = Annotated[
    BboxAOI | GeoJSONAOI | PointAOI | LineAOI | FileAOI | ProjectAOI,
    Field(discriminator="type", description="Area of interest; all coordinates lon,lat (WGS84)"),
]


@dataclass
class PreparedAOI:
    kind: str
    geometry: Polygon  # lon/lat, may contain holes (dropped when encoded)
    bbox: tuple[float, float, float, float] | None  # set for kind == "bbox"
    area_km2: float
    parts: int = 1
    holes: int = 0
    warnings: list[str] = field(default_factory=list)
    buffer_ft: float | None = None

    def summary(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "area_km2": round(self.area_km2, 4),
            "parts": self.parts,
            "method": "single",
            "superset": False,
            "simplified": False,
            "buffer_ft": self.buffer_ft,
            "bounds": [round(v, 6) for v in self.geometry.bounds],
        }


def geodesic_area_km2(geom: BaseGeometry) -> float:
    area, _ = _GEOD.geometry_area_perimeter(geom)
    return abs(area) / 1e6


# ---- coordinate walking ---------------------------------------------------------------------
def _pairs(coords: Any, depth: int) -> list[tuple[float, float]]:
    """Flatten nested GeoJSON coordinates of the given nesting depth into (x, y) pairs.

    Only shape and finiteness are checked here; the caller then runs ``_check_ranges`` (the
    swap test first, then the ranges), so lat,lon input gets the swap hint, not "out of range".
    """
    if depth == 0:
        if not isinstance(coords, list | tuple) or len(coords) < 2:
            raise EnviroDataError("invalid_input", "each position must be [lon, lat]")
        try:
            x, y = float(coords[0]), float(coords[1])
        except (TypeError, ValueError):
            raise EnviroDataError("invalid_input", "positions must be numbers") from None
        if isinstance(coords[0], bool) or isinstance(coords[1], bool):
            raise EnviroDataError("invalid_input", "positions must be numbers")
        if not (math.isfinite(x) and math.isfinite(y)):
            raise EnviroDataError("invalid_input", "coordinates must be finite numbers")
        return [(x, y)]
    if not isinstance(coords, list | tuple):
        raise EnviroDataError("invalid_input", "malformed GeoJSON coordinates")
    out: list[tuple[float, float]] = []
    for c in coords:
        out.extend(_pairs(c, depth - 1))
        if len(out) > MAX_VERTICES:
            raise EnviroDataError("aoi_too_large", f"the AOI has more than {MAX_VERTICES} vertices",
                                  hint="simplify the AOI or use a bbox")
    return out


def _check_ranges(pairs: list[tuple[float, float]]) -> None:
    reject_swapped(pairs)
    for x, y in pairs:
        check_lonlat(x, y)


_DEPTH = {"Point": 0, "MultiPoint": 1, "LineString": 1, "MultiLineString": 2, "Polygon": 2,
          "MultiPolygon": 3}


def _geometries(obj: Any) -> list[dict[str, Any]]:
    if not isinstance(obj, dict):
        raise EnviroDataError("invalid_input", "geometry must be a GeoJSON object")
    t = obj.get("type")
    if t == "Feature":
        g = obj.get("geometry")
        if not isinstance(g, dict):
            raise EnviroDataError("invalid_input", "Feature has no geometry")
        return _geometries(g)
    if t == "FeatureCollection":
        feats = obj.get("features")
        if not isinstance(feats, list) or not feats:
            raise EnviroDataError("invalid_input", "FeatureCollection has no features")
        out: list[dict[str, Any]] = []
        for f in feats:
            out.extend(_geometries(f))
        return out
    if t in _DEPTH:
        return [obj]
    raise EnviroDataError("invalid_input", "unsupported GeoJSON type (use Polygon, MultiPolygon, Feature, "
                                           "FeatureCollection, or Point/LineString with buffer_ft)")


def _count_parts(geom: BaseGeometry) -> int:
    return len(getattr(geom, "geoms", [geom]))


def _make_valid(g: BaseGeometry) -> BaseGeometry:
    if g.is_valid:
        return g
    try:
        return shapely.make_valid(g, method="structure", keep_collapsed=False)
    except TypeError:  # pragma: no cover - older shapely/GEOS
        return shapely.make_valid(g)


def union_or_fail(parts: list[BaseGeometry]) -> Polygon | MultiPolygon:
    """make_valid each part, then union_all. Fails (never drops parts) on any problem."""
    failed: list[int] = []
    valid: list[BaseGeometry] = []
    # Explode multi-part inputs first: make_valid on a MultiPolygon with overlapping members
    # can return the symmetric difference (dropping the overlap), so each member is repaired
    # on its own and the members are then unioned.
    exploded: list[BaseGeometry] = []
    for p in parts:
        exploded.extend(getattr(p, "geoms", [p]))
    for i, p in enumerate(exploded):
        try:
            v = _make_valid(p)
        except Exception:  # noqa: BLE001
            failed.append(i)
            continue
        polys = [g for g in getattr(v, "geoms", [v]) if isinstance(g, Polygon | MultiPolygon) and not g.is_empty]
        if not polys:
            failed.append(i)
            continue
        valid.append(shapely.union_all(polys) if len(polys) > 1 else polys[0])
    if failed:
        raise EnviroDataError("aoi_union_failed", "some AOI parts are not valid polygons",
                              details={"failed_parts": failed})
    try:
        u = shapely.union_all(valid)
    except Exception:  # noqa: BLE001
        raise EnviroDataError("aoi_union_failed", "the AOI parts could not be merged",
                              details={"failed_parts": list(range(len(exploded)))}) from None
    if not isinstance(u, Polygon | MultiPolygon) or u.is_empty:
        raise EnviroDataError("aoi_union_failed", "the merged AOI is not a polygon",
                              details={"failed_parts": list(range(len(exploded)))})
    return u


def prepare_aoi(aoi: Any, *, max_area_km2: float) -> PreparedAOI:
    """Validate and convert an AOI model into a single lon/lat polygon. No I/O."""
    warnings: list[str] = []
    buffer_ft: float | None = None
    bbox_t: tuple[float, float, float, float] | None = None

    if isinstance(aoi, FileAOI):
        raise EnviroDataError("invalid_input", "file AOIs are not available in this version (they arrive in M1b)",
                              hint="use a geojson, bbox, point or line AOI")
    if isinstance(aoi, ProjectAOI):
        raise EnviroDataError("invalid_input",
                              "project AOIs are not available in this version (they need an account; M2)",
                              hint="use a geojson, bbox, point or line AOI")

    if isinstance(aoi, BboxAOI):
        minx, miny, maxx, maxy = (float(v) for v in aoi.bbox)
        for v in (minx, miny, maxx, maxy):
            if not math.isfinite(v):
                raise EnviroDataError("invalid_input", "bbox values must be finite")
        reject_swapped([(minx, miny), (maxx, maxy)])
        check_lonlat(minx, miny)
        check_lonlat(maxx, maxy)
        if not (minx < maxx and miny < maxy):
            raise EnviroDataError("invalid_input", "bbox must be [minLon,minLat,maxLon,maxLat] with min < max")
        geom: BaseGeometry = box(minx, miny, maxx, maxy)
        kind = "bbox"
        bbox_t = (minx, miny, maxx, maxy)
        parts = 1
    elif isinstance(aoi, PointAOI):
        reject_swapped([(aoi.lon, aoi.lat)])
        check_lonlat(aoi.lon, aoi.lat)
        buffer_ft = aoi.buffer_ft
        geom = buffer_feet(Point(aoi.lon, aoi.lat), buffer_ft)
        kind = "point"
        parts = 1
    elif isinstance(aoi, LineAOI):
        pts = _pairs(aoi.coordinates, 1)
        _check_ranges(pts)
        line = LineString(pts)
        if line.length == 0:
            raise EnviroDataError("invalid_input", "line must have at least two distinct points")
        buffer_ft = aoi.buffer_ft
        geom = buffer_feet(line, buffer_ft)
        kind = "line"
        parts = 1
    elif isinstance(aoi, GeoJSONAOI):
        geoms = _geometries(aoi.geometry)
        all_pairs: list[tuple[float, float]] = []
        shapes: list[BaseGeometry] = []
        for g in geoms:
            t = g["type"]
            pairs = _pairs(g.get("coordinates"), _DEPTH[t])
            all_pairs.extend(pairs)
            if len(all_pairs) > MAX_VERTICES:
                raise EnviroDataError("aoi_too_large", f"the AOI has more than {MAX_VERTICES} vertices",
                                      hint="simplify the AOI or use a bbox")
            if t in ("Point", "MultiPoint", "LineString", "MultiLineString") and aoi.buffer_ft is None:
                raise EnviroDataError("invalid_input", "points and lines need buffer_ft",
                                      hint="add buffer_ft (feet), or use the point/line AOI types")
            try:
                s = shape(g)
            except Exception:  # noqa: BLE001
                raise EnviroDataError("invalid_input", "malformed GeoJSON geometry") from None
            if s.is_empty:
                raise EnviroDataError("invalid_input", "empty GeoJSON geometry")
            shapes.append(s)
        _check_ranges(all_pairs)
        n_parts = sum(_count_parts(s) for s in shapes)
        if n_parts > MAX_PARTS:
            raise EnviroDataError("aoi_too_large", f"the AOI has more than {MAX_PARTS} parts",
                                  hint="merge the parts or use a bbox")
        polys: list[BaseGeometry] = []
        buffer_ft = aoi.buffer_ft
        for s in shapes:
            if buffer_ft is not None:
                polys.append(buffer_feet(s, buffer_ft))
            else:
                polys.append(s)
        geom = union_or_fail(polys)
        kind = "geojson"
        parts = _count_parts(geom)
    else:  # pragma: no cover - the discriminated union prevents this
        raise EnviroDataError("invalid_input", "unknown AOI type")

    if kind != "geojson":
        geom = union_or_fail([geom])
    if isinstance(geom, MultiPolygon):
        if len(geom.geoms) == 1:
            geom = geom.geoms[0]
        else:
            raise EnviroDataError(
                "invalid_input",
                f"the AOI has {len(geom.geoms)} separate parts after merging; multi-part AOIs arrive in M1b",
                hint="send one polygon (for example the parts' convex hull or a bbox), or query each part",
            )
    assert isinstance(geom, Polygon)
    area = geodesic_area_km2(geom)
    if area > max_area_km2:
        raise EnviroDataError(
            "aoi_too_large", f"the AOI is {area:,.0f} km²; the limit for queries is {max_area_km2:,.0f} km²",
            details={"area_km2": round(area, 1), "limit_km2": max_area_km2},
        )
    w = outside_nm_warning(geom.bounds)
    if w:
        warnings.append(w)
    return PreparedAOI(kind=kind, geometry=geom, bbox=bbox_t, area_km2=area, parts=parts,
                       holes=len(geom.interiors), warnings=warnings, buffer_ft=buffer_ft)
