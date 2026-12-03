"""Local AOI files: the ``file`` AOI variant (design §3.4 "Local AOI files", §10.1).

- Only files inside ``ENVIRODATA_FILES_DIR`` are read. ``realpath()`` resolves symlinks, and
  the resolved path must lie inside ``realpath(ENVIRODATA_FILES_DIR)``.
- Inputs are capped at 25 MB (the UI's limit).
- ``.geojson`` / ``.json`` are parsed with the stdlib. ``.zip`` (shapefile), ``.gpkg``, ``.kml``
  and ``.kmz`` need the optional ``[files]`` extra (pyogrio).
- Archives are checked before parsing, from the zip central directory only: at most 1,000
  entries and 200 MB uncompressed, and no absolute or ``..`` entry names. They are read in
  place through GDAL's ``/vsizip/`` and never extracted.
- Sources in another CRS are reprojected to EPSG:4326 (lon/lat) with pyproj.
- **GDAL is never trusted to pick the format.** GDAL chooses its driver from the file content,
  and some drivers (OGR VRT, GDALG, HTTP, WFS, ...) open other local files or URLs named in
  the content, which would bypass the ENVIRODATA_FILES_DIR containment, the size and archive
  caps and the site allowlist. So (1) before GDAL sees a file, its bytes must match its
  extension (GeoPackage header and application_id, shapefile magic, a ``<kml>`` root with no
  VRT markup or DTD); (2) every vector driver except Shapefile, GPKG and KML is skipped via
  ``GDAL_SKIP`` before pyogrio is first imported (``_lock_down_gdal``; process-wide, as
  nothing else here uses GDAL); and (3) GDAL's HTTP access is pointed at an unroutable proxy.

The result is GeoJSON in lon/lat; ``prepare_aoi`` then applies exactly the checks of the
``geojson`` variant (ranges, swap detection, vertex and part caps, union-or-fail). Paths are
never logged; messages name the file by its sanitized basename only.
"""

from __future__ import annotations

import json
import os
import re
import sys
import warnings as warnings_mod
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from shapely.geometry import mapping, shape
from shapely.geometry.base import BaseGeometry

from ..client.errors import EnviroDataError
from ..safety.sanitize import sanitize_text

MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 1000
MAX_ARCHIVE_UNCOMPRESSED = 200 * 1024 * 1024
JSON_SUFFIXES = (".geojson", ".json")
OGR_SUFFIXES = (".zip", ".gpkg", ".kml", ".kmz")
FILES_EXTRA_HINT = (
    "install the optional [files] extra (pip install 'envirodata-mcp[files]', or uv sync --extra files), "
    "or convert the file to GeoJSON"
)
FILES_DIR_HINT = (
    "set ENVIRODATA_FILES_DIR (in the MCP client's env block) to the folder that holds your AOI files, "
    "or send the shape as a geojson AOI"
)
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
CONTENT_MISMATCH = "the AOI file content does not match its extension"
SQLITE_MAGIC = b"SQLite format 3\x00"
GPKG_APPLICATION_IDS = (b"GPKG", b"GP10", b"GP11")
SHP_MAGIC = b"\x00\x00\x27\x0a"
_SCAN_CHUNK = 1024 * 1024
# Markup that must never reach GDAL inside a KML: VRT data sources (opened by content) and DTDs.
_KML_FORBIDDEN = (b"ogrvrtdatasource", b"<!doctype", b"<!entity")
_KML_ROOT_RE = re.compile(rb"<(?:[A-Za-z_][\w.-]*:)?kml[\s>/]")
# Vector drivers GDAL must not use for AOI files: everything but ESRI Shapefile, GPKG and KML.
# Names with spaces (e.g. "MapInfo File") cannot be listed; the content checks cover them.
GDAL_SKIP_DRIVERS = (
    "ADBC AIVector AVCBin AVCE00 AmigoCloud CSV CSW Carto DGN DXF EDIGEO EEDA ESRIJSON Elasticsearch "
    "FlatGeobuf GDALG GML GPSBabel GPX GTFS GeoJSON GeoJSONSeq GeoRSS HTTP Idrisi JML JSONFG LIBKML LVBAG "
    "MBTiles MVT MapML MiraMonVector NGW OAPIF ODS OGCAPI OGR_GMT OGR_PDS OGR_VRT OSM OpenFileGDB PCIDSK PDF "
    "PDS4 PGDUMP PLSCENES PMTiles S57 SQLite SXF Selafin TopoJSON VDV VFK VICAR VRT WAsP WFS XLSX"
)
# Read at use time, so they apply even if pyogrio was imported before ``_lock_down_gdal``.
GDAL_CONFIG = {
    "GDAL_HTTP_PROXY": "127.0.0.1:9",
    "GDAL_HTTPS_PROXY": "127.0.0.1:9",
    "CPL_VSIL_CURL_ALLOWED_EXTENSIONS": ".envirodata-no-network",
    "LIBKML_RESOLVE_STYLE": "NO",
}


@dataclass
class LoadedFile:
    geojson: dict[str, Any]  # a FeatureCollection in lon/lat
    name: str  # sanitized basename, safe to show
    warnings: list[str] = field(default_factory=list)


def display_name(path: str) -> str:
    return sanitize_text(os.path.basename(path), 80, html=False) or "file"


# ---- path checks ------------------------------------------------------------------------------
def resolve_in_files_dir(path: str, files_dir: Path | None) -> str:
    """Return the real path of ``path`` if it lies inside ``files_dir`` (symlinks resolved)."""
    if files_dir is None:
        raise EnviroDataError("invalid_input", "file AOIs are turned off: ENVIRODATA_FILES_DIR is not set",
                              hint=FILES_DIR_HINT)
    if not path.strip() or "\x00" in path:
        raise EnviroDataError("invalid_input", "the AOI file path is empty or malformed")
    root = os.path.realpath(files_dir)
    if not os.path.isdir(root):
        raise EnviroDataError("invalid_input", "ENVIRODATA_FILES_DIR does not exist or is not a folder",
                              hint=FILES_DIR_HINT)
    cand = path if os.path.isabs(path) else os.path.join(root, path)
    real = os.path.realpath(cand)
    try:
        inside = os.path.commonpath([root, real]) == root and real != root
    except ValueError:  # different drives (Windows)
        inside = False
    if not inside:
        raise EnviroDataError("invalid_input", "the AOI file must be inside ENVIRODATA_FILES_DIR",
                              hint="give a path relative to ENVIRODATA_FILES_DIR; links that lead outside it "
                                   "are refused")
    return real


def _check_size(real: str, name: str) -> None:
    try:
        st = os.stat(real)
    except FileNotFoundError:
        raise EnviroDataError("invalid_input", "the AOI file was not found", details={"file": name}) from None
    except OSError:
        raise EnviroDataError("invalid_input", "the AOI file cannot be read", details={"file": name}) from None
    if not os.path.isfile(real):
        raise EnviroDataError("invalid_input", "the AOI path is not a regular file", details={"file": name})
    if st.st_size > MAX_FILE_BYTES:
        raise EnviroDataError("aoi_too_large", "the AOI file is larger than 25 MB",
                              hint="simplify the AOI or send a smaller file",
                              details={"file": name, "bytes": st.st_size, "limit_bytes": MAX_FILE_BYTES})


# ---- archives -----------------------------------------------------------------------------------
def _eocd_entry_count(real: str) -> int | None:
    """Entry count from the zip's end-of-central-directory record (None if absent or zip64)."""
    with open(real, "rb") as fp:
        fp.seek(0, os.SEEK_END)
        size = fp.tell()
        tail = min(size, 22 + 65_535)
        fp.seek(size - tail)
        data = fp.read(tail)
    i = data.rfind(b"PK\x05\x06")
    if i < 0 or len(data) - i < 22:
        return None
    total = int.from_bytes(data[i + 10:i + 12], "little")
    return None if total == 0xFFFF else total


def check_archive(real: str, name: str) -> list[str]:
    """Validate a zip's central directory before anything is parsed; return the entry names."""
    early = _eocd_entry_count(real)
    if early is not None and early > MAX_ARCHIVE_ENTRIES:
        raise EnviroDataError("aoi_too_large", f"the archive has more than {MAX_ARCHIVE_ENTRIES} entries",
                              details={"file": name})
    try:
        with zipfile.ZipFile(real) as zf:
            infos = zf.infolist()
    except (zipfile.BadZipFile, OSError, ValueError):
        raise EnviroDataError("invalid_input", "the AOI file is not a valid zip archive",
                              details={"file": name}) from None
    if len(infos) > MAX_ARCHIVE_ENTRIES:
        raise EnviroDataError("aoi_too_large", f"the archive has more than {MAX_ARCHIVE_ENTRIES} entries",
                              details={"file": name})
    total = sum(max(0, i.file_size) for i in infos)
    if total > MAX_ARCHIVE_UNCOMPRESSED:
        raise EnviroDataError("aoi_too_large", "the archive expands to more than 200 MB",
                              details={"file": name})
    names: list[str] = []
    for info in infos:
        n = info.filename.replace("\\", "/")
        if n.startswith("/") or _DRIVE_RE.match(n) or ".." in n.split("/") or "\x00" in n:
            raise EnviroDataError("invalid_input", "the archive contains an absolute or '..' entry path",
                                  details={"file": name})
        names.append(info.filename)
    return names


def _pick_entry(names: list[str], suffix: str, layer: str | None, name: str) -> str:
    cands = [n for n in names if n.lower().endswith(suffix) and not n.startswith("__MACOSX/")]
    if suffix == ".kml" and layer is None:
        docs = [n for n in cands if n.lower() == "doc.kml"]
        if docs:
            return docs[0]
    if suffix == ".shp" and layer is not None:
        want = layer.lower()
        cands = [n for n in cands if n.lower() == want or os.path.splitext(os.path.basename(n))[0].lower() == want]
    if not cands:
        raise EnviroDataError("invalid_input", f"the archive holds no matching {suffix} file",
                              details={"file": name})
    if len(cands) > 1:
        raise EnviroDataError(
            "invalid_input", f"the archive holds {len(cands)} {suffix} files; choose one with aoi.layer",
            details={"file": name, "entries": [sanitize_text(c, 80, html=False) for c in cands[:20]]},
        )
    return cands[0]


# ---- CRS --------------------------------------------------------------------------------------------
def _is_lonlat(crs: Any) -> bool:
    from pyproj import CRS

    try:
        c = CRS.from_user_input(crs)
    except Exception:  # noqa: BLE001
        raise EnviroDataError("invalid_input", "the AOI file's coordinate reference system is not recognised",
                              hint="save the file in EPSG:4326 (lon/lat) or another standard CRS") from None
    return c.equals(CRS.from_epsg(4326), ignore_axis_order=True) or c.equals(CRS("OGC:CRS84"))


def _reproject(geoms: list[BaseGeometry], crs: Any) -> list[BaseGeometry]:
    import numpy as np
    import shapely
    from pyproj import Transformer

    tr = Transformer.from_crs(crs, "EPSG:4326", always_xy=True)

    def fn(coords: Any) -> Any:
        x, y = tr.transform(coords[:, 0], coords[:, 1])
        return np.column_stack([x, y])

    return [shapely.transform(g, fn) for g in geoms]


def _explode(geoms: list[BaseGeometry]) -> list[BaseGeometry]:
    out: list[BaseGeometry] = []
    for g in geoms:
        if g is None or g.is_empty:
            continue
        if g.geom_type == "GeometryCollection":
            out.extend(_explode(list(g.geoms)))  # type: ignore[attr-defined]
        else:
            out.append(g)
    return out


def _collection(geoms: list[BaseGeometry]) -> dict[str, Any]:
    return {"type": "FeatureCollection",
            "features": [{"type": "Feature", "properties": {}, "geometry": mapping(g)} for g in geoms]}


# ---- readers ------------------------------------------------------------------------------------------
def _read_json(real: str, name: str, warnings: list[str]) -> dict[str, Any]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(real, flags)
    except OSError:
        raise EnviroDataError("invalid_input", "the AOI file cannot be read", details={"file": name}) from None
    with os.fdopen(fd, "rb") as fh:
        data = fh.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise EnviroDataError("aoi_too_large", "the AOI file is larger than 25 MB", details={"file": name})
    try:
        obj = json.loads(data.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError):
        raise EnviroDataError("invalid_input", "the AOI file is not valid GeoJSON", details={"file": name}) from None
    if not isinstance(obj, dict):
        raise EnviroDataError("invalid_input", "the AOI file is not a GeoJSON object", details={"file": name})
    crs_name = _legacy_crs_name(obj.get("crs"), name)
    if crs_name is not None and not _is_lonlat(crs_name):
        geoms = _explode([shape(g) for g in _walk_geometries(obj)])
        if not geoms:
            raise EnviroDataError("invalid_input", "the AOI file has no geometries", details={"file": name})
        warnings.append("the AOI file was reprojected to EPSG:4326 (lon/lat)")
        return _collection(_reproject(geoms, crs_name))
    return obj


def _legacy_crs_name(crs: Any, name: str) -> str | None:
    """The name of a legacy (pre-RFC 7946) ``crs`` member, or None when there is none.

    ``"crs": null`` and link-type members (no ``name``) mean lon/lat. A member of the wrong shape
    is refused rather than guessed: its coordinates may well not be lon/lat.
    """
    if crs is None:
        return None
    props = crs.get("properties") if isinstance(crs, dict) else None
    crs_name = props.get("name") if isinstance(props, dict) else None
    if not isinstance(props, dict) or not (crs_name is None or isinstance(crs_name, str)):
        raise EnviroDataError("invalid_input", "the AOI file has a malformed crs member",
                              hint="remove the crs member (GeoJSON is lon/lat) or save the file as EPSG:4326",
                              details={"file": name})
    return crs_name


def _walk_geometries(obj: Any) -> list[dict[str, Any]]:
    """Geometry objects of a GeoJSON object (malformed members are left to prepare_aoi's checks)."""
    if not isinstance(obj, dict):
        raise EnviroDataError("invalid_input", "malformed GeoJSON in the AOI file")
    t = obj.get("type")
    if t == "FeatureCollection":
        out: list[dict[str, Any]] = []
        for f in obj.get("features") or []:
            out.extend(_walk_geometries(f))
        return out
    if t == "Feature":
        g = obj.get("geometry")
        return _walk_geometries(g) if isinstance(g, dict) else []
    try:
        shape(obj)
    except Exception:  # noqa: BLE001
        raise EnviroDataError("invalid_input", "malformed GeoJSON in the AOI file") from None
    return [obj]


# ---- content checks (before GDAL sees anything) --------------------------------------------------
def _mismatch(name: str) -> EnviroDataError:
    return EnviroDataError("invalid_input", CONTENT_MISMATCH, details={"file": name},
                           hint="send a real .geojson, .gpkg, .kml, .kmz or zipped shapefile")


def _check_gpkg_header(head: bytes, name: str) -> None:
    if len(head) < 72 or head[:16] != SQLITE_MAGIC or head[68:72] not in GPKG_APPLICATION_IDS:
        raise _mismatch(name)


def _check_kml_stream(read: Any, name: str) -> None:
    """``read(n)`` yields the KML bytes. The first element must be ``<kml>`` (after an optional
    XML declaration, comments and processing instructions), and no VRT markup or DTD may appear."""
    head = read(_SCAN_CHUNK)
    _check_kml_root(head, name)
    tail = b""
    chunk = head
    while chunk:
        window = (tail + chunk).lower()
        if any(m in window for m in _KML_FORBIDDEN):
            raise _mismatch(name)
        tail = window[-32:]
        chunk = read(_SCAN_CHUNK)


def _check_kml_root(head: bytes, name: str) -> None:
    i = 3 if head.startswith(b"\xef\xbb\xbf") else 0
    n = len(head)
    while True:
        while i < n and head[i:i + 1] in b" \t\r\n":
            i += 1
        if head.startswith(b"<?", i):
            end = b"?>"
        elif head.startswith(b"<!--", i):
            end = b"-->"
        else:
            break
        j = head.find(end, i)
        if j < 0:
            raise _mismatch(name)
        i = j + len(end)
    if not _KML_ROOT_RE.match(head, i):
        raise _mismatch(name)


def _check_plain_file(real: str, suffix: str, name: str) -> None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(real, flags)
    except OSError:
        raise EnviroDataError("invalid_input", "the AOI file cannot be read", details={"file": name}) from None
    with os.fdopen(fd, "rb") as fh:
        if suffix == ".gpkg":
            _check_gpkg_header(fh.read(100), name)
        else:  # .kml (size already capped at 25 MB)
            _check_kml_stream(fh.read, name)


def _check_archive_entry(real: str, inner: str, suffix: str, name: str) -> None:
    try:
        with zipfile.ZipFile(real) as zf, zf.open(inner) as fh:
            if suffix == ".zip":  # the .shp entry
                if fh.read(4) != SHP_MAGIC:
                    raise _mismatch(name)
            else:  # .kmz: the inner .kml (the archive's total size is already capped)
                _check_kml_stream(fh.read, name)
    except EnviroDataError:
        raise
    except (zipfile.BadZipFile, OSError, ValueError, RuntimeError, NotImplementedError, EOFError):
        raise EnviroDataError("invalid_input", "the AOI file is not a valid zip archive",
                              details={"file": name}) from None


def _lock_down_gdal() -> None:
    """Skip the redirecting/unneeded GDAL drivers. GDAL reads ``GDAL_SKIP`` when pyogrio is first
    imported, so this must run before that import; afterwards it has no effect (the content
    checks still apply)."""
    if "pyogrio" in sys.modules:
        return
    have = os.environ.get("GDAL_SKIP", "")
    want = set(GDAL_SKIP_DRIVERS.split())
    missing = want - set(have.replace(",", " ").split())
    if missing:
        os.environ["GDAL_SKIP"] = " ".join(x for x in (have.strip(), " ".join(sorted(missing))) if x)


def _ogr_read(pyogrio: Any, raw: Any, src: str, layer: str | None, name: str, max_features: int) -> tuple[Any, Any]:
    # GDAL warnings name the full path; they are silenced here, never logged.
    with warnings_mod.catch_warnings():
        warnings_mod.simplefilter("ignore")
        if layer is None:
            layers = pyogrio.list_layers(src)
            if len(layers) > 1:
                raise EnviroDataError(
                    "invalid_input", f"the AOI file has {len(layers)} layers; choose one with aoi.layer",
                    details={"file": name,
                             "layers": [sanitize_text(str(row[0]), 80, html=False) for row in layers[:20]]},
                )
        meta, _fids, wkb, _fields = raw.read(src, layer=layer, columns=[], read_geometry=True, force_2d=True,
                                             max_features=max_features + 1)
    return meta, wkb


def _read_ogr(real: str, suffix: str, layer: str | None, name: str, max_features: int,
              warnings: list[str]) -> dict[str, Any]:
    layer_arg = layer
    src = real
    inner: str | None = None
    if suffix in (".zip", ".kmz"):  # archive checks come first and need no extra
        names = check_archive(real, name)
        inner = _pick_entry(names, ".shp" if suffix == ".zip" else ".kml", layer if suffix == ".zip" else None, name)
        src = f"/vsizip/{real}/{inner}"
        if suffix == ".zip":
            layer_arg = None
    _lock_down_gdal()
    try:
        import pyogrio
        import shapely
        from pyogrio import raw
    except ImportError:
        raise EnviroDataError("invalid_input",
                              f"reading {suffix} AOI files needs the optional [files] extra (pyogrio)",
                              hint=FILES_EXTRA_HINT) from None
    # GDAL picks its driver by content, so the content must match the extension first.
    if inner is not None:
        _check_archive_entry(real, inner, suffix, name)
    else:
        _check_plain_file(real, suffix, name)
    pyogrio.set_gdal_config_options(GDAL_CONFIG)
    try:
        meta, wkb = _ogr_read(pyogrio, raw, src, layer_arg, name, max_features)
    except EnviroDataError:
        raise
    except Exception:  # noqa: BLE001 - GDAL messages can carry the path; never echoed
        raise EnviroDataError("invalid_input", "the AOI file could not be read (or the layer does not exist)",
                              details={"file": name}) from None
    if wkb is None:
        raise EnviroDataError("invalid_input", "the AOI file has no geometries", details={"file": name})
    if len(wkb) > max_features:
        raise EnviroDataError("aoi_too_large", f"the AOI file has more than {max_features} features",
                              hint="simplify the AOI or use a bbox", details={"file": name})
    geoms = _explode([shapely.from_wkb(g) for g in wkb if g is not None])
    if not geoms:
        raise EnviroDataError("invalid_input", "the AOI file has no geometries", details={"file": name})
    crs = meta.get("crs") if isinstance(meta, dict) else None
    if not crs:
        warnings.append("the AOI file has no coordinate reference system; assumed EPSG:4326 (lon/lat)")
    elif not _is_lonlat(crs):
        geoms = _reproject(geoms, crs)
        warnings.append("the AOI file was reprojected to EPSG:4326 (lon/lat)")
    return _collection(geoms)


def load_file_aoi(path: str, layer: str | None, files_dir: Path | None, *, max_features: int) -> LoadedFile:
    """Read a local AOI file into lon/lat GeoJSON (synchronous; files are small)."""
    real = resolve_in_files_dir(path, files_dir)
    name = display_name(real)
    suffix = os.path.splitext(real)[1].lower()
    if suffix not in JSON_SUFFIXES + OGR_SUFFIXES:
        raise EnviroDataError("invalid_input", "unsupported AOI file type",
                              hint="use .geojson or .json (or .zip shapefile, .gpkg, .kml, .kmz with the [files] "
                                   "extra)", details={"file": name})
    _check_size(real, name)
    warnings: list[str] = []
    if suffix in JSON_SUFFIXES:
        obj = _read_json(real, name, warnings)
    else:
        obj = _read_ogr(real, suffix, layer, name, max_features, warnings)
    return LoadedFile(geojson=obj, name=name, warnings=warnings)
