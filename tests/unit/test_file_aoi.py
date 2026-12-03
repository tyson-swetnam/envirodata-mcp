"""File AOIs (design §3.4 "Local AOI files"): path containment, size and archive checks, readers.

All files are written in-test under tmp_path; nothing binary is stored in tests/fixtures.
"""

from __future__ import annotations

import json
import os
import struct
import sys
import zipfile
from pathlib import Path

import httpx
import pytest
from mcp import Client
from pydantic import TypeAdapter

from envirodata_mcp.client.errors import EnviroDataError
from envirodata_mcp.config import load_settings
from envirodata_mcp.geo import files as F
from envirodata_mcp.geo.aoi import AOI, prepare_aoi
from envirodata_mcp.server import build_server
from tests.conftest import ORIGIN, attr_payload, make_state, row

BIG = 1e9
_AOI = TypeAdapter(AOI)


def sq(x0, y0, d=0.1):
    return [[x0, y0], [x0 + d, y0], [x0 + d, y0 + d], [x0, y0 + d], [x0, y0]]


@pytest.fixture
def root(tmp_path) -> Path:
    d = tmp_path / "aoi_files"
    d.mkdir()
    return d


def prep_file(root, path, **kw):
    return prepare_aoi(_AOI.validate_python({"type": "file", "path": str(path), **kw}), max_area_km2=BIG,
                       files_dir=root)


def err_of(root, path, **kw) -> EnviroDataError:
    with pytest.raises(EnviroDataError) as ei:
        prep_file(root, path, **kw)
    return ei.value


def write_json(path: Path, obj) -> Path:
    path.write_text(json.dumps(obj), encoding="utf-8")
    return path


def fc(*rings):
    return {"type": "FeatureCollection", "features": [
        {"type": "Feature", "properties": {"name": "x"}, "geometry": {"type": "Polygon", "coordinates": [r]}}
        for r in rings]}


# ---- GeoJSON ---------------------------------------------------------------------------------------------
def test_geojson_file_relative_and_absolute(root):
    write_json(root / "two.geojson", fc(sq(-106.7, 35.0), sq(-105.0, 36.0)))
    prep = prep_file(root, "two.geojson")
    assert prep.kind == "file" and prep.parts == 2 and prep.method == "per_part"
    prep2 = prep_file(root, root / "two.geojson")
    assert prep2.area_km2 == pytest.approx(prep.area_km2)
    (root / "sub").mkdir()
    write_json(root / "sub" / "one.json", {"type": "Polygon", "coordinates": [sq(-106.7, 35.0)]})
    assert prep_file(root, "sub/one.json").method == "single"


def test_geojson_points_need_buffer(root):
    write_json(root / "pts.geojson", {"type": "MultiPoint", "coordinates": [[-106.6, 35.0], [-106.5, 35.1]]})
    e = err_of(root, "pts.geojson")
    assert e.code == "invalid_input" and "buffer_ft" in e.message
    prep = prep_file(root, "pts.geojson", buffer_ft=500)
    assert prep.buffer_ft == 500 and prep.area_km2 > 0


def test_geojson_legacy_crs_is_reprojected(root):
    from pyproj import Transformer

    tr = Transformer.from_crs("EPSG:4326", "EPSG:3857", always_xy=True)
    ring = [list(tr.transform(x, y)) for x, y in sq(-106.7, 35.0)]
    write_json(root / "merc.geojson", {"type": "FeatureCollection",
                                       "crs": {"type": "name", "properties": {"name": "EPSG:3857"}},
                                       "features": [{"type": "Feature", "properties": {},
                                                     "geometry": {"type": "Polygon", "coordinates": [ring]}}]})
    prep = prep_file(root, "merc.geojson")
    minx, miny, maxx, maxy = prep.geometry.bounds
    assert minx == pytest.approx(-106.7, abs=1e-6) and maxy == pytest.approx(35.1, abs=1e-6)
    assert any("reprojected" in w for w in prep.warnings)


def test_geojson_file_caps_and_errors(root):
    ring = [[-106.7 + i * 1e-5, 35.0 + (i % 2) * 1e-5] for i in range(5001)]
    write_json(root / "many.geojson", {"type": "Polygon", "coordinates": [ring]})
    assert err_of(root, "many.geojson").code == "aoi_too_large"
    write_json(root / "parts.geojson", fc(*[sq(-108 + i * 0.3, 34.0) for i in range(11)]))
    assert err_of(root, "parts.geojson").code == "aoi_too_large"
    (root / "bad.geojson").write_text("{not json", encoding="utf-8")
    assert err_of(root, "bad.geojson").code == "invalid_input"
    (root / "notes.txt").write_text("x", encoding="utf-8")
    assert "unsupported" in err_of(root, "notes.txt").message
    e = err_of(root, "missing.geojson")
    assert e.code == "invalid_input" and "not found" in e.message and e.details["file"] == "missing.geojson"
    write_json(root / "swapped.geojson", {"type": "Polygon", "coordinates": [[[y, x] for x, y in sq(-106.7, 35.0)]]})
    assert "lat,lon" in err_of(root, "swapped.geojson").hint


def test_size_cap(root):
    big = root / "big.geojson"
    with open(big, "wb") as fh:  # sparse: no real disk use
        fh.truncate(F.MAX_FILE_BYTES + 1)
    e = err_of(root, "big.geojson")
    assert e.code == "aoi_too_large" and "25 MB" in e.message


# ---- path containment ----------------------------------------------------------------------------------------
def test_files_dir_unset(root):
    with pytest.raises(EnviroDataError) as ei:
        prepare_aoi(_AOI.validate_python({"type": "file", "path": "a.geojson"}), max_area_km2=BIG)
    assert ei.value.code == "invalid_input" and "ENVIRODATA_FILES_DIR" in ei.value.hint


def test_dotdot_escape_refused(root, tmp_path):
    write_json(tmp_path / "outside.geojson", fc(sq(-106.7, 35.0)))
    for p in ("../outside.geojson", "sub/../../outside.geojson", str(tmp_path / "outside.geojson")):
        e = err_of(root, p)
        assert e.code == "invalid_input" and "inside ENVIRODATA_FILES_DIR" in e.message
    assert err_of(root, ".").code == "invalid_input"  # the folder itself


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlinks unavailable")
def test_symlink_escape_refused_inside_link_allowed(root, tmp_path):
    write_json(tmp_path / "secret.geojson", fc(sq(-106.7, 35.0)))
    (root / "link.geojson").symlink_to(tmp_path / "secret.geojson")
    e = err_of(root, "link.geojson")
    assert e.code == "invalid_input" and "inside" in e.message
    (root / "dirlink").symlink_to(tmp_path, target_is_directory=True)
    assert err_of(root, "dirlink/secret.geojson").code == "invalid_input"
    write_json(root / "real.geojson", fc(sq(-106.7, 35.0)))
    (root / "alias.geojson").symlink_to(root / "real.geojson")
    assert prep_file(root, "alias.geojson").kind == "file"


def test_files_dir_itself_a_symlink(tmp_path):
    real = tmp_path / "real_root"
    real.mkdir()
    write_json(real / "a.geojson", fc(sq(-106.7, 35.0)))
    link = tmp_path / "root_link"
    link.symlink_to(real, target_is_directory=True)
    assert prep_file(link, "a.geojson").kind == "file"


# ---- archive checks (before parsing; no pyogrio needed) ----------------------------------------------------
def _zip(path: Path, entries: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(zipfile.ZipInfo(name), data)
    return path


def test_zip_too_many_entries(root):
    _zip(root / "many.zip", {f"f{i}.txt": b"" for i in range(F.MAX_ARCHIVE_ENTRIES + 1)})
    e = err_of(root, "many.zip")
    assert e.code == "aoi_too_large" and "entries" in e.message


def test_zip_uncompressed_size_from_central_directory(root):
    path = _zip(root / "bomb.zip", {"a.shp": b"x" * 10})
    data = bytearray(path.read_bytes())
    cd = data.rfind(b"PK\x01\x02")
    struct.pack_into("<I", data, cd + 24, F.MAX_ARCHIVE_UNCOMPRESSED + 1)  # claimed uncompressed size
    path.write_bytes(bytes(data))
    e = err_of(root, "bomb.zip")
    assert e.code == "aoi_too_large" and "200 MB" in e.message


@pytest.mark.parametrize("bad", ["/abs/a.shp", "../a.shp", "x/../../a.shp", "C:/a.shp", "..\\a.shp"])
def test_zip_unsafe_entry_names(root, bad):
    _zip(root / "evil.zip", {bad: b"x"})
    e = err_of(root, "evil.zip")
    assert e.code == "invalid_input" and "'..'" in e.message


def test_not_a_zip(root):
    (root / "fake.zip").write_bytes(b"not a zip at all")
    assert "zip" in err_of(root, "fake.zip").message


def test_zip_without_shapefile(root):
    _zip(root / "empty.zip", {"readme.txt": b"x"})
    assert ".shp" in err_of(root, "empty.zip").message


def test_missing_extra_names_it(root, monkeypatch):
    (root / "a.gpkg").write_bytes(b"SQLite format 3\x00")
    monkeypatch.setitem(sys.modules, "pyogrio", None)
    e = err_of(root, "a.gpkg")
    assert e.code == "invalid_input" and "[files]" in e.message and "files" in e.hint


# ---- OGR readers (need the [files] extra) -----------------------------------------------------------------
def _write_ogr(path: Path, polys, *, driver: str, crs: str = "EPSG:4326", layer: str | None = None,
               append: bool = False) -> None:
    np = pytest.importorskip("numpy")
    raw = pytest.importorskip("pyogrio.raw")
    import shapely

    geoms = np.array([shapely.to_wkb(p) for p in polys], dtype=object)
    raw.write(str(path), geoms, [], [], driver=driver, geometry_type="Polygon", crs=crs, layer=layer,
              append=append)


def _boxes(*rings):
    from shapely.geometry import Polygon

    return [Polygon(r) for r in rings]


def test_zipped_shapefile(root, tmp_path):
    pytest.importorskip("pyogrio")
    work = tmp_path / "work"
    work.mkdir()
    _write_ogr(work / "parcels.shp", _boxes(sq(-106.7, 35.0), sq(-105.0, 36.0)), driver="ESRI Shapefile")
    with zipfile.ZipFile(root / "parcels.zip", "w") as zf:
        for f in work.iterdir():
            zf.write(f, f"data/{f.name}")
    prep = prep_file(root, "parcels.zip")
    assert prep.kind == "file" and prep.parts == 2 and prep.method == "per_part"
    assert not os.path.exists(root / "data")  # read in place, never extracted
    # two shapefiles: aoi.layer chooses one
    with zipfile.ZipFile(root / "parcels.zip", "a") as zf:
        for f in work.iterdir():
            zf.write(f, f"other/{f.stem}2{f.suffix}")
    e = err_of(root, "parcels.zip")
    assert "aoi.layer" in e.message and len(e.details["entries"]) == 2
    assert prep_file(root, "parcels.zip", layer="parcels2").parts == 2


def test_geopackage_reprojected_and_layers(root):
    pytest.importorskip("pyogrio")
    utm = F._reproject(_boxes(sq(-106.7, 35.0)), "EPSG:4326")  # identity check of the helper first
    from pyproj import Transformer

    tr = Transformer.from_crs("EPSG:4326", "EPSG:32613", always_xy=True)
    utm = [type(p)([tr.transform(x, y) for x, y in p.exterior.coords]) for p in utm]
    _write_ogr(root / "site.gpkg", utm, driver="GPKG", crs="EPSG:32613", layer="site")
    prep = prep_file(root, "site.gpkg")
    minx, miny, maxx, maxy = prep.geometry.bounds
    assert minx == pytest.approx(-106.7, abs=1e-4) and maxy == pytest.approx(35.1, abs=1e-4)
    assert any("reprojected" in w for w in prep.warnings)
    _write_ogr(root / "site.gpkg", _boxes(sq(-105.0, 36.0)), driver="GPKG", layer="other", append=True)
    e = err_of(root, "site.gpkg")
    assert "2 layers" in e.message and e.details["layers"] == ["site", "other"]
    assert prep_file(root, "site.gpkg", layer="other").geometry.bounds[0] == pytest.approx(-105.0)
    assert err_of(root, "site.gpkg", layer="nope").code == "invalid_input"


def test_kmz(root, tmp_path):
    pytest.importorskip("pyogrio")
    _write_ogr(tmp_path / "doc.kml", _boxes(sq(-106.7, 35.0)), driver="KML")
    with zipfile.ZipFile(root / "area.kmz", "w") as zf:
        zf.write(tmp_path / "doc.kml", "doc.kml")
    prep = prep_file(root, "area.kmz")
    assert prep.kind == "file" and prep.geometry.bounds[0] == pytest.approx(-106.7)


def test_corrupt_gpkg_message_has_no_path(root):
    pytest.importorskip("pyogrio")
    (root / "broken.gpkg").write_bytes(b"SQLite format 3\x00" + b"\x00" * 100)
    e = err_of(root, "broken.gpkg")
    assert e.code == "invalid_input"
    assert str(root) not in json.dumps(e.to_dict())


# ---- GDAL must not be redirected by file content (OGR VRT, other drivers) ---------------------------------
def _vrt_to(tmp_path: Path) -> bytes:
    """OGR VRT XML pointing at a GeoJSON file outside the files folder."""
    outside = tmp_path / "outside"
    outside.mkdir(exist_ok=True)
    write_json(outside / "secret.geojson", fc(sq(-104.0, 33.0)))
    return (f'<OGRVRTDataSource><OGRVRTLayer name="x"><SrcDataSource>{outside / "secret.geojson"}'
            f'</SrcDataSource><SrcLayer>secret</SrcLayer></OGRVRTLayer></OGRVRTDataSource>').encode()


@pytest.mark.parametrize("kind", ["kml", "gpkg", "zip", "kmz", "kml_inner"])
def test_vrt_content_is_refused_before_gdal(root, tmp_path, kind):
    pytest.importorskip("pyogrio")
    vrt = _vrt_to(tmp_path)
    if kind == "kml":
        (root / "aoi.kml").write_bytes(vrt)
        path = "aoi.kml"
    elif kind == "gpkg":
        (root / "aoi.gpkg").write_bytes(vrt)
        path = "aoi.gpkg"
    elif kind == "zip":
        _zip(root / "z.zip", {"a.shp": vrt, "a.shx": b"", "a.dbf": b""})
        path = "z.zip"
    elif kind == "kmz":
        _zip(root / "k.kmz", {"doc.kml": vrt})
        path = "k.kmz"
    else:  # a <kml> root that carries VRT markup inside it
        (root / "aoi.kml").write_bytes(b'<?xml version="1.0"?>\n<!-- x -->\n<kml>' + vrt + b"</kml>")
        path = "aoi.kml"
    e = err_of(root, path)
    assert e.code == "invalid_input" and e.message == F.CONTENT_MISMATCH
    assert str(tmp_path) not in json.dumps(e.to_dict())


def test_content_checks():
    F._check_kml_root(b'\xef\xbb\xbf<?xml version="1.0" encoding="UTF-8"?>\n<!-- c -->\n<kml xmlns="x">', "f")
    F._check_kml_root(b"<kml:kml xmlns:kml='x'>", "f")
    for bad in (b"<OGRVRTDataSource>", b"<!DOCTYPE kml><kml>", b"<kmlx>", b"<?xml", b""):
        with pytest.raises(EnviroDataError):
            F._check_kml_root(bad, "f")
    header = bytearray(F.SQLITE_MAGIC + b"\x00" * 84)
    with pytest.raises(EnviroDataError):  # plain SQLite: no GeoPackage application_id
        F._check_gpkg_header(bytes(header), "f")
    header[68:72] = b"GPKG"
    F._check_gpkg_header(bytes(header), "f")


def test_gdal_lockdown_in_a_fresh_process(tmp_path):
    """GDAL_SKIP only works before pyogrio's first import, so check it in a new interpreter (no network)."""
    pytest.importorskip("pyogrio")
    import subprocess
    import textwrap

    script = textwrap.dedent(f"""
        import json, zipfile
        from pathlib import Path
        from envirodata_mcp.geo import files as F
        F._lock_down_gdal()
        import numpy as np, pyogrio, shapely
        from pyogrio import raw
        from shapely.geometry import box
        drivers = pyogrio.list_drivers()
        root = Path({str(tmp_path)!r})
        g = np.array([shapely.to_wkb(box(-106.7, 35.0, -106.6, 35.1))], dtype=object)
        for fname, drv in (("a.gpkg", "GPKG"), ("a.kml", "KML"), ("w/a.shp", "ESRI Shapefile")):
            (root / fname).parent.mkdir(exist_ok=True)
            raw.write(str(root / fname), g, [], [], driver=drv, geometry_type="Polygon", crs="EPSG:4326")
        with zipfile.ZipFile(root / "a.zip", "w") as zf:
            for f in (root / "w").iterdir():
                zf.write(f, f.name)
        bounds = [F.load_file_aoi(n, None, root, max_features=10).geojson["features"][0]["geometry"]["type"]
                  for n in ("a.gpkg", "a.kml", "a.zip")]
        print(json.dumps({{"drivers": sorted(drivers), "read": bounds}}))
    """)
    env = {k: v for k, v in os.environ.items() if k != "GDAL_SKIP"}
    out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, env=env, timeout=60,
                         cwd=str(Path(__file__).resolve().parents[2]))
    assert out.returncode == 0, out.stderr[-2000:]
    res = json.loads(out.stdout.strip().splitlines()[-1])
    for d in ("OGR_VRT", "GDALG", "HTTP", "GeoJSON", "GML", "LIBKML", "SQLite", "WFS", "GPSBabel"):
        assert d not in res["drivers"]
    for d in ("ESRI Shapefile", "GPKG", "KML"):
        assert d in res["drivers"]
    assert res["read"] == ["Polygon", "Polygon", "Polygon"]


@pytest.mark.parametrize("crs", [{"type": "name", "properties": "EPSG:2903"}, {"type": "name", "properties": None},
                                 {"type": "name", "properties": {"name": 3857}}, "EPSG:3857", ["x"]])
def test_malformed_legacy_crs_is_invalid_input(root, crs):
    write_json(root / "a.geojson", {"type": "Polygon", "coordinates": [sq(-106.7, 35.0)], "crs": crs})
    e = err_of(root, "a.geojson")
    assert e.code == "invalid_input" and "malformed crs" in e.message


def test_null_or_link_crs_means_lonlat(root):
    write_json(root / "a.geojson", {"type": "Polygon", "coordinates": [sq(-106.7, 35.0)], "crs": None})
    assert prep_file(root, "a.geojson").geometry.bounds[0] == pytest.approx(-106.7)
    write_json(root / "b.geojson", {"type": "Polygon", "coordinates": [sq(-106.7, 35.0)],
                                    "crs": {"type": "link", "properties": {"href": "x", "type": "proj4"}}})
    assert prep_file(root, "b.geojson").geometry.bounds[0] == pytest.approx(-106.7)


# ---- through the MCP layer ----------------------------------------------------------------------------------
async def test_query_features_with_file_aoi(env, router, root, caplog):
    write_json(root / "site.geojson", fc(sq(-106.7, 35.0)))
    s = load_settings({**env, "ENVIRODATA_FILES_DIR": str(root)})
    server = build_server(s, state=make_state(s, router))
    route = router.get(f"{ORIGIN}/ogc/attributes/syn_air_sites").mock(
        return_value=httpx.Response(200, json=attr_payload([row(1)], total=1)))
    async with Client(server) as c:
        res = await c.call_tool("query_features", {"layer": 17, "aoi": {"type": "file", "path": "site.geojson"}})
        assert not res.is_error, res.content[0].text
        out = res.structured_content
        assert out["aoi"]["kind"] == "file" and out["total_count"] == 1
        assert "aoi_coordinates" in str(route.calls[0].request.url)
        res = await c.call_tool("query_features", {"layer": 17, "aoi": {"type": "file", "path": "../x.geojson"}})
        assert res.is_error and res.structured_content["error"]["code"] == "invalid_input"
    assert str(root) not in caplog.text and "site.geojson" not in caplog.text


# ---- file AOIs through summarize_area and render_map (design §9.1, §12 M1b) -------------------------------------
def _png(w: int, h: int) -> bytes:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGBA", (w, h), (0, 0, 0, 0)).save(buf, format="PNG")
    return buf.getvalue()


def _attr_by_part(request):
    """A synthetic /ogc/attributes for a two-part file AOI: west matches ids 1-2, east 2-3 (id 2 in both)."""
    from urllib.parse import parse_qs, urlsplit

    qs = {k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()}
    ring = json.loads(qs["aoi_coordinates"])
    assert isinstance(ring[0][0], float)  # one outer ring per request
    rows = [row(1), row(2)] if ring[0][0] < -105.5 else [row(2), row(3)]
    if qs.get("ids_only") == "1":
        return httpx.Response(200, json={"synthetic": True, "ids": [r["id"] for r in rows], "row_keys": ["id"],
                                         "returned_count": len(rows), "truncated": False})
    return httpx.Response(200, json=attr_payload(rows, total=len(rows)))


async def test_summarize_area_with_file_aoi(env, router, root, caplog):
    write_json(root / "two.geojson", fc(sq(-106.7, 35.0), sq(-105.0, 36.0)))
    write_json(root / "one.geojson", fc(sq(-106.7, 35.0)))
    s = load_settings({**env, "ENVIRODATA_FILES_DIR": str(root)})
    server = build_server(s, state=make_state(s, router))
    route = router.get(f"{ORIGIN}/ogc/attributes/syn_air_sites").mock(side_effect=_attr_by_part)
    async with Client(server) as c:
        res = await c.call_tool("summarize_area", {"aoi": {"type": "file", "path": "two.geojson"}, "layers": [17],
                                                   "rows_per_layer": 3})
        assert not res.is_error, res.content[0].text
        out = res.structured_content
        assert out["aoi"]["kind"] == "file" and out["aoi"]["parts"] == 2 and out["aoi"]["method"] == "per_part"
        layer = out["layers"][0]
        assert layer["total_count_by_part"] == [2, 2] and layer["total_count_upper_bound"] == 4
        assert layer["total_count"] == 3 and layer["count_exactness"] == "exact"
        assert sorted(r["id"] for r in layer["rows"]) == [1, 2, 3]  # id 2 listed once
        assert len(route.calls) == 4  # 2 parts x (page + ids_only)
        res = await c.call_tool("summarize_area", {"aoi": {"type": "file", "path": "one.geojson"}, "layers": [17]})
        assert not res.is_error, res.content[0].text
        out = res.structured_content
        assert out["aoi"]["kind"] == "file" and out["aoi"]["method"] == "single"
        assert out["layers"][0]["total_count"] == 2
    assert str(root) not in caplog.text and "geojson" not in caplog.text


async def test_render_map_with_file_aoi(env, router, root, caplog):
    import base64

    write_json(root / "site.geojson", fc(sq(-106.7, 35.0)))
    s = load_settings({**env, "ENVIRODATA_FILES_DIR": str(root)})
    server = build_server(s, state=make_state(s, router))

    def handler(request):
        from urllib.parse import parse_qs, urlsplit

        q = {k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()}
        return httpx.Response(200, content=_png(int(q["WIDTH"]), int(q["HEIGHT"])),
                              headers={"content-type": "image/png"})

    route = router.get(f"{ORIGIN}/ogc/wms/syn_air_sites").mock(side_effect=handler)
    async with Client(server) as c:
        res = await c.call_tool("render_map", {"layers": [17], "aoi": {"type": "file", "path": "site.geojson"},
                                               "width": 256})
    assert not res.is_error, res.content[0].text
    out = res.structured_content
    assert out["aoi"]["kind"] == "file" and out["width"] == 256
    minlon, minlat, maxlon, maxlat = out["bbox"]
    assert minlon < -106.7 and maxlon > -106.6 and minlat < 35.0 and maxlat > 35.1  # AOI bounds plus padding
    assert len(route.calls) == 1
    imgs = [b for b in res.content if b.type == "image"]
    assert len(imgs) == 1 and base64.b64decode(imgs[0].data).startswith(b"\x89PNG")
    assert str(root) not in caplog.text and "site.geojson" not in caplog.text


@pytest.mark.parametrize("tool,args", [
    ("summarize_area", {"layers": [17]}),
    ("render_map", {"layers": [17], "width": 256}),
    ("query_features", {"layer": 17}),
])
async def test_file_aoi_without_files_dir_is_a_structured_error(settings, router, tool, args):
    assert settings.files_dir is None
    server = build_server(settings, state=make_state(settings, router))
    attr = router.get(f"{ORIGIN}/ogc/attributes/syn_air_sites")
    wms = router.get(f"{ORIGIN}/ogc/wms/syn_air_sites")
    async with Client(server) as c:
        res = await c.call_tool(tool, {**args, "aoi": {"type": "file", "path": "site.geojson"}})
    assert res.is_error
    err = res.structured_content["error"]
    assert err["code"] == "invalid_input" and "ENVIRODATA_FILES_DIR" in (err["hint"] or "")
    assert not attr.called and not wms.called  # refused before any data request
