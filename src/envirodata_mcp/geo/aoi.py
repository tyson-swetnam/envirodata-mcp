"""AOI input models and local AOI preparation (design §3.4, §9.0).

Variants: ``bbox``, ``geojson`` (Polygon / MultiPolygon / Feature / FeatureCollection; points
and lines need ``buffer_ft``), ``point``, ``line`` and ``file`` (a local file inside
``ENVIRODATA_FILES_DIR``; see ``geo/files.py``). Parts are validated, made valid and unioned
(union-or-fail; shapes are never dropped).

A MultiPolygon after the union (at most 10 parts) is queried either as its convex hull, when
the hull is at most 1.5x the parts' area and fits the caps (``method="hull"``, a superset), or
part by part (``method="per_part"``; design §3.4 "Multi-part AOIs"). ``project`` needs an
account: the tools resolve it to the project's GeoJSON first (``tools/account.py``), so
``prepare_aoi`` itself, which does no I/O, refuses it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal

import shapely
from pydantic import BaseModel, ConfigDict, Field
from pyproj import Geod
from shapely.geometry import LineString, MultiPolygon, Point, Polygon, box, shape
from shapely.geometry.base import BaseGeometry
from shapely.geometry.polygon import orient

from ..client.errors import EnviroDataError
from .axis import check_lonlat, outside_nm_warning, reject_swapped
from .buffer import MAX_BUFFER_FT, MIN_BUFFER_FT, buffer_feet

MAX_VERTICES = 5000
MAX_PARTS = 10
HULL_RATIO = 1.5  # design §3.4: hull area <= 1.5 x the sum of the part areas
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
    path: str = Field(max_length=1000, description=(
        "file inside ENVIRODATA_FILES_DIR (relative to it, or absolute): .geojson/.json; .zip (shapefile), "
        ".gpkg, .kml, .kmz with the optional [files] extra"))
    layer: str | None = Field(None, max_length=255,
                              description="layer name (multi-layer files) or .shp name inside a .zip")
    buffer_ft: BufferFt | None = Field(None, description="needed when the file holds points or lines")


class ProjectAOI(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["project"]
    project_id: int = Field(ge=1, le=999_999_999, description=(
        "id of one of your EnviroData-NM projects (see list_projects); uses the area of interest of its latest "
        "revision. Needs a configured account"))


AOI = Annotated[
    BboxAOI | GeoJSONAOI | PointAOI | LineAOI | FileAOI | ProjectAOI,
    Field(discriminator="type", description="Area of interest; all coordinates lon,lat (WGS84)"),
]


@dataclass
class PreparedAOI:
    kind: str
    geometry: Polygon | MultiPolygon  # the unioned AOI in lon/lat; may contain holes
    bbox: tuple[float, float, float, float] | None  # set for kind == "bbox"
    area_km2: float
    parts: int = 1
    holes: int = 0
    warnings: list[str] = field(default_factory=list)
    buffer_ft: float | None = None
    method: str = "single"  # "single" | "hull" | "per_part"
    # The polygons actually sent, one request ring each: the AOI itself, its hull, or its parts.
    query_polygons: list[Polygon] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.query_polygons:
            self.query_polygons = [g for g in getattr(self.geometry, "geoms", [self.geometry])]
        if len(self.query_polygons) > 1:
            self.method = "per_part"

    @property
    def per_part(self) -> bool:
        return self.method == "per_part"

    @property
    def query_parts(self) -> int:
        return len(self.query_polygons)

    def summary(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "kind": self.kind,
            "area_km2": round(self.area_km2, 4),
            "parts": self.parts,
            "method": self.method,
            "superset": self.method == "hull",
            "simplified": False,
            "buffer_ft": self.buffer_ft,
            "bounds": [round(v, 6) for v in self.geometry.bounds],
        }
        if self.per_part:
            d["may_repeat_across_parts"] = True
        return d


def geodesic_area_km2(geom: BaseGeometry) -> float:
    """Geodesic area; each polygon is oriented first so parts never cancel out."""
    total = 0.0
    for g in getattr(geom, "geoms", [geom]):
        if isinstance(g, Polygon):
            g = orient(g, sign=1.0)
        area, _ = _GEOD.geometry_area_perimeter(g)
        total += abs(area)
    return total / 1e6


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


def _geojson_geometry(obj: Any, buffer_ft: float | None) -> Polygon | MultiPolygon:
    """The ``geojson`` variant's checks (also used for file AOIs): ranges, caps, union-or-fail."""
    geoms = _geometries(obj)
    all_pairs: list[tuple[float, float]] = []
    shapes: list[BaseGeometry] = []
    for g in geoms:
        t = g["type"]
        pairs = _pairs(g.get("coordinates"), _DEPTH[t])
        all_pairs.extend(pairs)
        if len(all_pairs) > MAX_VERTICES:
            raise EnviroDataError("aoi_too_large", f"the AOI has more than {MAX_VERTICES} vertices",
                                  hint="simplify the AOI or use a bbox")
        if t in ("Point", "MultiPoint", "LineString", "MultiLineString") and buffer_ft is None:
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
    for s in shapes:
        polys.append(buffer_feet(s, buffer_ft) if buffer_ft is not None else s)
    return union_or_fail(polys)


def prepare_aoi(aoi: Any, *, max_area_km2: float, files_dir: Path | None = None,
                area_cap_for: str = "queries") -> PreparedAOI:
    """Validate and convert an AOI model into lon/lat polygon(s). File AOIs read a local file."""
    warnings: list[str] = []
    buffer_ft: float | None = None
    bbox_t: tuple[float, float, float, float] | None = None

    if isinstance(aoi, ProjectAOI):
        raise EnviroDataError("invalid_input",
                              "project AOIs are not available here (they are resolved with an account first)",
                              hint="use a geojson, bbox, point, line or file AOI")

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
    elif isinstance(aoi, PointAOI):
        reject_swapped([(aoi.lon, aoi.lat)])
        check_lonlat(aoi.lon, aoi.lat)
        buffer_ft = aoi.buffer_ft
        geom = buffer_feet(Point(aoi.lon, aoi.lat), buffer_ft)
        kind = "point"
    elif isinstance(aoi, LineAOI):
        pts = _pairs(aoi.coordinates, 1)
        _check_ranges(pts)
        line = LineString(pts)
        if line.length == 0:
            raise EnviroDataError("invalid_input", "line must have at least two distinct points")
        buffer_ft = aoi.buffer_ft
        geom = buffer_feet(line, buffer_ft)
        kind = "line"
    elif isinstance(aoi, GeoJSONAOI):
        buffer_ft = aoi.buffer_ft
        geom = _geojson_geometry(aoi.geometry, buffer_ft)
        kind = "geojson"
    elif isinstance(aoi, FileAOI):
        from .files import load_file_aoi

        loaded = load_file_aoi(aoi.path, aoi.layer, files_dir, max_features=MAX_VERTICES)
        warnings.extend(loaded.warnings)
        buffer_ft = aoi.buffer_ft
        geom = _geojson_geometry(loaded.geojson, buffer_ft)
        kind = "file"
    else:  # pragma: no cover - the discriminated union prevents this
        raise EnviroDataError("invalid_input", "unknown AOI type")

    if kind not in ("geojson", "file"):
        geom = union_or_fail([geom])
    polys = [g for g in getattr(geom, "geoms", [geom]) if isinstance(g, Polygon)]
    if len(polys) > MAX_PARTS:
        raise EnviroDataError("aoi_too_large", f"the AOI has more than {MAX_PARTS} parts after merging",
                              hint="merge the parts or use a bbox")
    final: Polygon | MultiPolygon = polys[0] if len(polys) == 1 else MultiPolygon(polys)
    area = geodesic_area_km2(final)
    if area > max_area_km2:
        raise EnviroDataError(
            "aoi_too_large", f"the AOI is {area:,.0f} km²; the limit for {area_cap_for} is {max_area_km2:,.0f} km²",
            details={"area_km2": round(area, 1), "limit_km2": max_area_km2},
        )
    w = outside_nm_warning(final.bounds)
    if w:
        warnings.append(w)
    method = "single"
    query: list[Polygon] = [polys[0]] if len(polys) == 1 else list(polys)
    if len(polys) > 1:
        hull = final.convex_hull
        hull_area = geodesic_area_km2(hull) if isinstance(hull, Polygon) else math.inf
        if isinstance(hull, Polygon) and hull_area <= HULL_RATIO * area and hull_area <= max_area_km2:
            method = "hull"
            query = [hull]
            warnings.append(
                f"the AOI's {len(polys)} parts lie close together, so their convex hull ({hull_area:,.2f} km², "
                f"vs {area:,.2f} km² for the parts) is queried as one area; results are a superset of the parts"
            )
        else:
            method = "per_part"
    holes = sum(len(p.interiors) for p in polys)
    return PreparedAOI(kind=kind, geometry=final, bbox=bbox_t, area_km2=area, parts=len(polys), holes=holes,
                       warnings=warnings, buffer_ft=buffer_ft, method=method, query_polygons=query)
