"""Feet buffers in a local azimuthal-equidistant projection (design §3.4)."""

from __future__ import annotations

from functools import lru_cache

import numpy as np
import shapely
from pyproj import CRS, Transformer
from shapely.geometry.base import BaseGeometry

FT_TO_M = 0.3048
MIN_BUFFER_FT = 1.0
MAX_BUFFER_FT = 52_800.0
QUAD_SEGS = 16


@lru_cache(maxsize=64)
def _aeqd(lon0: float, lat0: float) -> tuple[Transformer, Transformer]:
    crs = CRS.from_proj4(
        f"+proj=aeqd +lat_0={lat0:.6f} +lon_0={lon0:.6f} +x_0=0 +y_0=0 +ellps=WGS84 +units=m +no_defs"
    )
    fwd = Transformer.from_crs("EPSG:4326", crs, always_xy=True)
    inv = Transformer.from_crs(crs, "EPSG:4326", always_xy=True)
    return fwd, inv


def local_transformers(geom: BaseGeometry) -> tuple[Transformer, Transformer]:
    c = geom.centroid if not geom.is_empty else None
    lon0, lat0 = (c.x, c.y) if c is not None and not c.is_empty else (0.0, 0.0)
    return _aeqd(round(lon0, 4), round(lat0, 4))


def _apply(geom: BaseGeometry, tr: Transformer) -> BaseGeometry:
    def fn(coords):  # (N, 2) array -> (N, 2) array
        x, y = tr.transform(coords[:, 0], coords[:, 1])
        return np.column_stack([x, y])

    return shapely.transform(geom, fn)


def to_local(geom: BaseGeometry, fwd: Transformer) -> BaseGeometry:
    return _apply(geom, fwd)


def to_lonlat(geom: BaseGeometry, inv: Transformer) -> BaseGeometry:
    return _apply(geom, inv)


def buffer_feet(geom: BaseGeometry, feet: float) -> BaseGeometry:
    """Buffer a lon/lat geometry by ``feet`` (metres = feet x 0.3048) and return lon/lat."""
    metres = float(feet) * FT_TO_M
    fwd, inv = local_transformers(geom)
    local = to_local(geom, fwd)
    buffered = shapely.buffer(local, metres, quad_segs=QUAD_SEGS)
    return to_lonlat(buffered, inv)
