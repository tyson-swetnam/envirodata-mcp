"""download_layer mode="save" (design §9.1 download_layer, §2.4 "Writing files", §10.1-§10.3).

Streams are respx-mocked with synthetic bodies generated here (no binary fixtures); every file
is written under tmp_path. Eval M1b 12e/12f give the observed headers and magic bytes.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import os
import stat
import zipfile
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from mcp import Client

from envirodata_mcp.client import http as H
from envirodata_mcp.client.budget import RequestBudget, budget_scope
from envirodata_mcp.config import load_settings
from envirodata_mcp.safety import files as F
from envirodata_mcp.safety.disclaimer import CAVEAT, DISCLAIMER, TERMS_URL
from envirodata_mcp.safety.provenance import CallContext
from envirodata_mcp.safety.quotas import QUOTA_NAME, SaveQuota
from envirodata_mcp.server import build_server
from envirodata_mcp.tools import public as P
from envirodata_mcp.tools.download import FORMATS, magic_ok
from tests.conftest import ORIGIN, make_state

DL17 = f"{ORIGIN}/data/download/layer/17"
TABLE = "syn_air_sites"
MB = 1024 * 1024
CT = {
    "geojson": "application/json",
    "shp": "application/zip",
    "gpkg": "application/geopackage+sqlite3",
    "kml": "application/vnd.google-earth.kml+xml; charset=utf-8",
}
EXT = {"geojson": "geojson", "shp": "zip", "gpkg": "gpkg", "kml": "kml"}


def body_for(fmt: str, size: int = 4000) -> bytes:
    """A synthetic file of about ``size`` bytes with the format's magic bytes."""
    if fmt == "geojson":
        head = b'{"synthetic": true, "type": "FeatureCollection", "features": [], "pad": "'
        return head + b"x" * max(0, size - len(head) - 2) + b'"}'
    if fmt == "shp":
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("synthetic.txt", "synthetic: true\n" + "x" * size)
        return buf.getvalue()
    if fmt == "gpkg":
        return b"SQLite format 3\x00" + b"\x00" * size
    return b'<?xml version="1.0" encoding="UTF-8"?>\n<kml><!-- synthetic: true -->' + b" " * size + b"</kml>"


async def chunked(data: bytes, size: int = 1000, *, after_first=None, delay: float = 0.0):
    first = True
    for i in range(0, len(data), size):
        yield data[i:i + size]
        if first and after_first is not None:
            await after_first()
        first = False
        if delay:
            await asyncio.sleep(delay)


def response(data: bytes, fmt: str = "geojson", *, filename: str | None = "default", ctype: str | None = None,
             content_length: int | None | bool = True, stream=None, status: int = 200) -> httpx.Response:
    headers = {"content-type": ctype if ctype is not None else CT[fmt]}
    if filename == "default":
        filename = f"{TABLE}.{EXT[fmt]}"
    if filename is not None:
        # "*=UTF-8''..." gives the RFC 5987 form (non-ASCII names).
        sep = "" if filename.startswith("*") else "="
        headers["content-disposition"] = f"attachment; filename{sep}{filename}"
    if content_length is True:
        headers["content-length"] = str(len(data))
    elif isinstance(content_length, int) and content_length is not False:
        headers["content-length"] = str(content_length)
    return httpx.Response(status, headers=headers, content=stream if stream is not None else chunked(data))


def listing(d) -> list[str]:
    return sorted(os.listdir(d)) if os.path.isdir(d) else []


@pytest.fixture
def dl_dir(tmp_path):
    return tmp_path / "downloads"


@pytest.fixture
def srv(settings, router):
    return build_server(settings, state=make_state(settings, router))


async def call(srv, args, progress=None):
    async with Client(srv) as c:
        res = await c.call_tool("download_layer", args, progress_callback=progress)
    assert res.structured_content is not None, res.content[0].text
    return res.structured_content, res.is_error


def save_args(fmt="geojson", **kw):
    return {"layer": 17, "format": fmt, "mode": "save", **kw}


# ---- happy path ---------------------------------------------------------------------------------
@pytest.mark.parametrize("fmt", ["geojson", "shp", "gpkg", "kml"])
async def test_save_each_format(srv, router, dl_dir, fmt):
    data = body_for(fmt)
    route = router.get(DL17).mock(return_value=response(data, fmt))
    out, err = await call(srv, save_args(fmt))
    assert not err, out
    name = f"{TABLE}.{EXT[fmt]}"
    assert out["mode"] == "save" and out["format"] == fmt
    assert out["path"] == os.path.join(os.path.realpath(dl_dir), name)
    assert out["bytes"] == len(data) and out["sha256"] == hashlib.sha256(data).hexdigest()
    assert out["content_type"] == CT[fmt].split(";")[0]
    assert out["provenance_sidecar"] == out["path"] + ".provenance.json"
    assert out["caveat"] == CAVEAT and out["meta"]["disclaimer"] == DISCLAIMER
    assert out["meta"]["provenance"][0]["endpoint"] == "/data/download/layer/{id}"
    assert "redistribut" in out["note"]
    with open(out["path"], "rb") as fh:
        assert fh.read() == data
    assert stat.S_IMODE(os.stat(out["path"]).st_mode) == 0o600
    assert listing(dl_dir) == sorted([name, name + ".provenance.json"])  # no temp files left
    # Exactly one GET (never HEAD), with the format and no compression.
    assert route.call_count == 1
    req = route.calls[0].request
    assert req.method == "GET" and parse_qs(urlsplit(str(req.url)).query) == {"format": [fmt]}
    assert req.headers["accept-encoding"] == "identity"
    if fmt == "shp":
        with zipfile.ZipFile(out["path"]) as z:
            assert z.namelist() == ["synthetic.txt"]


async def test_sidecar_contents(srv, router, dl_dir):
    data = body_for("geojson")
    router.get(DL17).mock(return_value=response(data))
    out, err = await call(srv, save_args())
    assert not err
    with open(out["provenance_sidecar"], encoding="utf-8") as fh:
        doc = json.load(fh)
    assert doc["file"] == f"{TABLE}.geojson"
    assert doc["layer"] == {"id": 17, "name": TABLE, "title": out["layer"]["title"]}
    assert doc["format"] == "geojson"
    assert doc["source_url"] == f"{ORIGIN}/data/download/layer/17?format=geojson"
    assert doc["retrieved_at"] == out["meta"]["retrieved_at"]
    assert doc["bytes"] == len(data) and doc["sha256"] == hashlib.sha256(data).hexdigest()
    assert doc["content_type"] == "application/json"
    assert doc["disclaimer"] == DISCLAIMER and doc["terms_url"] == TERMS_URL and doc["caveat"] == CAVEAT
    assert "own use" in doc["use_note"] and "redistributed" in doc["use_note"]
    assert set(doc) == {"file", "layer", "format", "source", "source_url", "retrieved_at", "bytes", "sha256",
                        "content_type", "original_sources", "catalog_version", "caveat", "disclaimer",
                        "terms_url", "use_note", "contact", "generator"}
    text = json.dumps(doc)
    assert str(dl_dir) not in text and "/home" not in text  # no local paths or user data
    assert stat.S_IMODE(os.stat(out["provenance_sidecar"]).st_mode) == 0o600


async def test_progress_reports_bytes_of_content_length(srv, router):
    data = body_for("geojson", 3 * MB)
    router.get(DL17).mock(return_value=response(data, stream=chunked(data, 256 * 1024)))
    seen = []

    async def progress(p, total, msg):
        seen.append((p, total, msg))

    out, err = await call(srv, save_args(), progress=progress)
    assert not err
    data_steps = [s for s in seen if s[2] == "bytes received"]
    assert len(data_steps) >= 3
    assert all(t == len(data) for _, t, _ in data_steps)
    assert data_steps[-1][0] == len(data)
    assert [p for p, _, _ in data_steps] == sorted(p for p, _, _ in data_steps)


async def test_download_dir_created_0700_with_parents(env, router, tmp_path):
    target = tmp_path / "a" / "b" / "downloads"
    s = load_settings({**env, "ENVIRODATA_DOWNLOAD_DIR": str(target)})
    srv = build_server(s, state=make_state(s, router))
    router.get(DL17).mock(return_value=response(body_for("geojson")))
    out, err = await call(srv, save_args())
    assert not err, out
    for d in (tmp_path / "a", tmp_path / "a" / "b", target):
        assert stat.S_IMODE(os.stat(d).st_mode) == 0o700, d


# ---- file names -----------------------------------------------------------------------------------
@pytest.mark.parametrize("raw,ext,expected", [
    ("syn_air_sites.geojson", "geojson", "syn_air_sites.geojson"),
    ("syn_air_sites.zip", "zip", "syn_air_sites.zip"),
    ("syn_air_sites.json", "geojson", "syn_air_sites.geojson"),  # forced to the expected extension
    ("../../etc/passwd", "kml", "passwd.kml"),
    ("..\\..\\windows\\evil.exe", "zip", "evil.zip"),
    ("/abs/path/name.gpkg", "gpkg", "name.gpkg"),
    ("Ünïcødé файл €.geojson", "geojson", "Unicde.geojson"),  # accents folded, the rest dropped
    (".bashrc", "kml", "syn_air_sites.kml"),  # hidden-file names fall back to the table
    ("..", "zip", "syn_air_sites.zip"),
    ("-rf --no-preserve-root.kml", "kml", "rf_--no-preserve-root.kml"),
    ("a\x00b\nc;rm.geojson", "geojson", "a_b_c_rm.geojson"),
    ("", "gpkg", "syn_air_sites.gpkg"),
    (None, "gpkg", "syn_air_sites.gpkg"),
    ("файл", "kml", "syn_air_sites.kml"),  # nothing ASCII left
])
def test_safe_filename(raw, ext, expected):
    assert F.safe_filename(raw, ext=ext, fallback=TABLE) == expected


def test_safe_filename_length_and_charset():
    name = F.safe_filename("x" * 500 + ".geojson", ext="geojson", fallback=TABLE)
    assert len(name) == 100 and name.endswith(".geojson")
    for i in (1, 12, 999):
        n = F.numbered(name, i)
        assert len(n) <= 100 and n.endswith(f"-{i}.geojson")
    weird = F.safe_filename("".join(chr(c) for c in range(1, 0x2FF)) + ".kml", ext="kml", fallback=TABLE)
    assert set(weird) <= set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-")


@pytest.mark.parametrize("header,expected", [
    ("attachment; filename=syn_air_sites.zip", "syn_air_sites.zip"),
    ('attachment; filename="with space.kml"', "with space.kml"),
    ("attachment; filename*=UTF-8''%2E%2E%2F%2E%2E%2Fevil.kml", "../../evil.kml"),
    ("attachment; filename=plain.kml; filename*=UTF-8''pr%C3%A9f.kml", "préf.kml"),
    ("attachment", None),
    (None, None),
])
def test_content_disposition_parsing(header, expected):
    assert F.filename_from_content_disposition(header) == expected


@pytest.mark.parametrize("filename,expected", [
    ("../../../../tmp/evil.geojson", "evil.geojson"),
    ("%2e%2e%2fevil.geojson", "2e_2e_2fevil.geojson"),
    ("x" * 300 + ".geojson", "x" * 92 + ".geojson"),
    ("*=UTF-8''%C3%9Cn%C3%AF.json", "Uni.geojson"),
    (None, f"{TABLE}.geojson"),  # no Content-Disposition: <table>.<ext>
])
async def test_tool_sanitizes_server_filename(srv, router, dl_dir, tmp_path, filename, expected):
    router.get(DL17).mock(return_value=response(body_for("geojson"), filename=filename))
    out, err = await call(srv, save_args())
    assert not err, out
    assert os.path.basename(out["path"]) == expected
    assert os.path.dirname(out["path"]) == os.path.realpath(dl_dir)
    assert not (tmp_path / "evil.geojson").exists()


# ---- never overwrite --------------------------------------------------------------------------------
async def test_existing_file_gets_a_suffix(srv, router, dl_dir):
    dl_dir.mkdir(mode=0o700)
    (dl_dir / f"{TABLE}.geojson").write_bytes(b"old")
    (dl_dir / f"{TABLE}-1.geojson").write_bytes(b"older")
    router.get(DL17).mock(side_effect=lambda req: response(body_for("geojson")))
    out, err = await call(srv, save_args())
    assert not err
    assert os.path.basename(out["path"]) == f"{TABLE}-2.geojson"
    assert os.path.basename(out["provenance_sidecar"]) == f"{TABLE}-2.geojson.provenance.json"
    assert (dl_dir / f"{TABLE}.geojson").read_bytes() == b"old"
    assert (dl_dir / f"{TABLE}-1.geojson").read_bytes() == b"older"
    out2, err = await call(srv, save_args())
    assert not err and os.path.basename(out2["path"]) == f"{TABLE}-3.geojson"


async def test_orphan_sidecar_name_is_skipped(srv, router, dl_dir):
    dl_dir.mkdir(mode=0o700)
    (dl_dir / f"{TABLE}.geojson.provenance.json").write_text("{}")
    router.get(DL17).mock(return_value=response(body_for("geojson")))
    out, err = await call(srv, save_args())
    assert not err
    assert os.path.basename(out["path"]) == f"{TABLE}-1.geojson"
    assert (dl_dir / f"{TABLE}.geojson.provenance.json").read_text() == "{}"


async def test_planted_symlink_at_final_name_is_not_followed(srv, router, dl_dir, tmp_path):
    dl_dir.mkdir(mode=0o700)
    victim = tmp_path / "victim.txt"
    victim.write_text("precious")
    os.symlink(victim, dl_dir / f"{TABLE}.geojson")
    os.symlink(tmp_path / "dangling-target", dl_dir / f"{TABLE}-1.geojson")
    router.get(DL17).mock(return_value=response(body_for("geojson")))
    out, err = await call(srv, save_args())
    assert not err
    assert os.path.basename(out["path"]) == f"{TABLE}-2.geojson"
    assert victim.read_text() == "precious"
    assert not (tmp_path / "dangling-target").exists()
    assert os.path.islink(dl_dir / f"{TABLE}.geojson") and os.path.islink(dl_dir / f"{TABLE}-1.geojson")


async def test_planted_symlink_at_temp_name_is_not_followed(srv, router, dl_dir, tmp_path, monkeypatch):
    dl_dir.mkdir(mode=0o700)
    victim = tmp_path / "victim.txt"
    victim.write_text("precious")
    tokens = iter(["a" * 16, "b" * 16, "c" * 16, "d" * 16])
    monkeypatch.setattr(F.secrets, "token_hex", lambda n: next(tokens))
    os.symlink(victim, dl_dir / f".{TABLE}.{'a' * 16}.part")
    router.get(DL17).mock(return_value=response(body_for("geojson")))
    out, err = await call(srv, save_args())
    assert not err, out
    assert victim.read_text() == "precious"
    assert os.path.islink(dl_dir / f".{TABLE}.{'a' * 16}.part")
    assert sorted(listing(dl_dir)) == sorted([f".{TABLE}.{'a' * 16}.part", f"{TABLE}.geojson",
                                              f"{TABLE}.geojson.provenance.json"])


def test_publish_falls_back_to_exclusive_copy_without_hard_links(tmp_path, monkeypatch):
    ddir = F.DownloadDir(tmp_path / "d")
    fd = ddir.open()
    try:
        (tmp_path / "d" / "f.kml").write_text("existing")

        def no_link(*a, **k):
            raise PermissionError(1, "Operation not permitted")

        monkeypatch.setattr(F.os, "link", no_link)
        with F.PendingFile(ddir, fd, "f.kml") as pf:
            pf.write(b"<?xml new")
            path = pf.publish("f.kml")
        assert os.path.basename(path) == "f-1.kml"
        assert (tmp_path / "d" / "f.kml").read_text() == "existing"
        assert (tmp_path / "d" / "f-1.kml").read_bytes() == b"<?xml new"
        assert listing(tmp_path / "d") == ["f-1.kml", "f.kml"]
    finally:
        os.close(fd)


# ---- the download directory's realpath ------------------------------------------------------------------
async def test_symlinked_download_dir_resolved_at_startup(env, router, tmp_path):
    real = tmp_path / "real-downloads"
    real.mkdir(mode=0o700)
    link = tmp_path / "link-downloads"
    os.symlink(real, link)
    s = load_settings({**env, "ENVIRODATA_DOWNLOAD_DIR": str(link)})
    srv = build_server(s, state=make_state(s, router))
    route = router.get(DL17).mock(return_value=response(body_for("kml"), "kml"))
    out, err = await call(srv, save_args("kml"))
    assert not err, out
    assert out["path"] == os.path.join(os.path.realpath(real), f"{TABLE}.kml")
    # Re-pointing the symlink after startup: refused before any request, nothing written anywhere.
    other = tmp_path / "elsewhere"
    other.mkdir()
    os.unlink(link)
    os.symlink(other, link)
    out, err = await call(srv, save_args("kml"))
    assert err and out["error"]["code"] == "forbidden_by_policy"
    assert route.call_count == 1
    assert listing(other) == []
    assert listing(real) == sorted([f"{TABLE}.kml", f"{TABLE}.kml.provenance.json"])


def test_realpath_change_while_saving_unpublishes(tmp_path, monkeypatch):
    ddir = F.DownloadDir(tmp_path / "d")
    fd = ddir.open()
    try:
        real_realpath = os.path.realpath
        monkeypatch.setattr(F.os.path, "realpath", lambda p: real_realpath(p) + "-moved")
        with F.PendingFile(ddir, fd, "x.kml") as pf:
            pf.write(b"<?xml")
            with pytest.raises(Exception) as ei:
                pf.publish("x.kml")
        assert ei.value.code == "forbidden_by_policy"
        assert listing(tmp_path / "d") == []
    finally:
        os.close(fd)


# ---- size caps ----------------------------------------------------------------------------------------------
async def test_content_length_over_cap_aborts_before_reading(srv, router, dl_dir):
    read = []

    async def body():
        read.append(True)
        yield b"{" + b" " * 100

    router.get(DL17).mock(return_value=response(b"", content_length=2 * MB + 1, stream=body()))
    out, err = await call(srv, save_args(max_mb=2))
    assert err and out["error"]["code"] == "too_large"
    assert out["error"]["details"]["max_mb"] == 2 and out["error"]["details"]["content_length"] == 2 * MB + 1
    assert "max_mb" in out["error"]["hint"]
    assert read == []
    assert listing(dl_dir) == []


async def test_stream_over_cap_aborts_and_deletes_partial(srv, router, dl_dir):
    data = body_for("geojson", 3 * MB)
    router.get(DL17).mock(return_value=response(data, content_length=False, stream=chunked(data, 128 * 1024)))
    out, err = await call(srv, save_args(max_mb=1))
    assert err and out["error"]["code"] == "too_large"
    assert "content_length" not in out["error"]["details"]
    assert listing(dl_dir) == []


async def test_default_max_mb_is_the_configured_limit(env, router, dl_dir):
    s = load_settings({**env, "ENVIRODATA_MAX_DOWNLOAD_MB": "1"})
    srv = build_server(s, state=make_state(s, router))
    data = body_for("gpkg", MB + 10)
    router.get(DL17).mock(return_value=response(data, "gpkg", content_length=False))
    out, err = await call(srv, save_args("gpkg"))
    assert err and out["error"]["code"] == "too_large" and out["error"]["details"]["max_mb"] == 1
    out, err = await call(srv, save_args("gpkg", max_mb=2))
    assert err and out["error"]["code"] == "invalid_input"
    assert listing(dl_dir) == []


@pytest.mark.parametrize("max_mb", [0, 101, 5000])
async def test_max_mb_range(srv, router, max_mb):
    route = router.get(DL17).mock(return_value=response(body_for("geojson")))
    out, err = await call(srv, save_args(max_mb=max_mb))
    assert err and out["error"]["code"] == "invalid_input"
    assert route.call_count == 0


# ---- content verification ---------------------------------------------------------------------------------
@pytest.mark.parametrize("fmt,data,ctype", [
    ("geojson", b"<html><body>error</body></html>" + b" " * 2000, "application/json"),  # wrong magic
    ("geojson", body_for("geojson"), "text/html"),  # wrong content type
    ("shp", body_for("gpkg"), "application/zip"),
    ("gpkg", body_for("shp"), "application/geopackage+sqlite3"),
    ("kml", body_for("geojson"), "application/vnd.google-earth.kml+xml"),
    ("kml", b"<?xm", "application/vnd.google-earth.kml+xml"),  # shorter than the magic
    ("shp", body_for("shp"), ""),  # no content type
])
async def test_wrong_magic_or_content_type(srv, router, dl_dir, fmt, data, ctype):
    route = router.get(DL17).mock(return_value=response(data, fmt, ctype=ctype))
    out, err = await call(srv, save_args(fmt))
    assert err and out["error"]["code"] == "upstream_error", out
    assert route.call_count == 1  # not retried
    assert listing(dl_dir) == []


def test_magic_checks():
    assert magic_ok(FORMATS["geojson"], b"\xef\xbb\xbf \n{")
    assert magic_ok(FORMATS["kml"], b"\n<?xml")
    assert not magic_ok(FORMATS["shp"], b" PK\x03\x04")
    assert not magic_ok(FORMATS["gpkg"], b"SQLite format 3 ")


async def test_truncated_body_is_rejected(srv, router, dl_dir):
    data = body_for("geojson")
    router.get(DL17).mock(return_value=response(data[:-100], content_length=len(data)))
    out, err = await call(srv, save_args())
    assert err and out["error"]["code"] == "upstream_error"
    assert listing(dl_dir) == []


async def test_empty_body(srv, router, dl_dir):
    router.get(DL17).mock(return_value=response(b"", content_length=0, stream=chunked(b"")))
    out, err = await call(srv, save_args())
    assert err and out["error"]["code"] == "empty_response"
    assert listing(dl_dir) == []


# ---- blocked, hidden, errors ------------------------------------------------------------------------------
@pytest.mark.parametrize("body,ctype", [
    (b"<html><body><p>Downloads are disabled for this layer.</p></body></html>", "text/html"),
    (b"", None),
])
async def test_403_is_download_blocked(srv, router, dl_dir, body, ctype):
    headers = {"content-type": ctype} if ctype else {}
    route = router.get(DL17).mock(return_value=httpx.Response(403, headers=headers, content=body))
    out, err = await call(srv, save_args())
    assert err and out["error"]["code"] == "download_blocked" and "nhnm@unm.edu" in out["error"]["hint"]
    assert route.call_count == 1
    assert listing(dl_dir) == []


async def test_blocked_and_hidden_refused_without_request(env, router, dl_dir):
    s = load_settings({**env, "ENVIRODATA_ENABLE_HIDDEN_TABLES": "1"})
    srv = build_server(s, state=make_state(s, router))
    route = router.get(url__regex=r".*/data/download/.*").mock(return_value=response(body_for("geojson")))
    out, err = await call(srv, {"layer": 332, "mode": "save"})
    assert err and out["error"]["code"] == "download_blocked"
    out, err = await call(srv, {"layer": "syn_hidden_mines", "mode": "save"})
    assert err and out["error"]["code"] == "invalid_input"
    assert route.call_count == 0
    assert not dl_dir.exists()


async def test_retry_before_headers_only(srv, router, dl_dir):
    data = body_for("geojson")
    route = router.get(DL17).mock(side_effect=[httpx.Response(503), response(data)])
    out, err = await call(srv, save_args())
    assert not err and route.call_count == 2 and out["meta"]["requests"] == 2


async def test_no_retry_once_the_body_is_streaming(srv, router, dl_dir):
    data = body_for("geojson", 5000)

    async def broken():
        yield data[:2000]
        raise httpx.ReadError("connection reset")

    route = router.get(DL17).mock(side_effect=lambda req: response(data, stream=broken()))
    out, err = await call(srv, save_args())
    assert err and out["error"]["code"] == "unavailable"
    assert route.call_count == 1
    assert listing(dl_dir) == []


async def test_redirect_not_followed(srv, router, dl_dir):
    router.get(DL17).mock(return_value=httpx.Response(302, headers={"location": "https://elsewhere.invalid/x"}))
    out, err = await call(srv, save_args())
    assert err and out["error"]["code"] == "unexpected_redirect"
    assert listing(dl_dir) == []


async def test_chunk_timeout(srv, router, dl_dir, monkeypatch):
    monkeypatch.setattr(H, "DOWNLOAD_CHUNK_TIMEOUT_S", 0.05)
    data = body_for("geojson", 5000)

    async def stall():
        await asyncio.sleep(5)

    router.get(DL17).mock(return_value=response(data, stream=chunked(data, 2000, after_first=stall)))
    out, err = await call(srv, save_args())
    assert err and out["error"]["code"] == "timeout" and "stopped" in out["error"]["message"]
    assert listing(dl_dir) == []


async def test_total_timeout(srv, router, dl_dir, monkeypatch):
    monkeypatch.setattr(H, "DOWNLOAD_CHUNK_TIMEOUT_S", 0.2)
    monkeypatch.setattr(H, "DOWNLOAD_TOTAL_TIMEOUT_S", 0.15)
    data = body_for("geojson", 200_000)
    router.get(DL17).mock(return_value=response(data, stream=chunked(data, 1000, delay=0.01)))
    out, err = await call(srv, save_args())
    assert err and out["error"]["code"] == "timeout" and "did not finish" in out["error"]["message"]
    assert listing(dl_dir) == []


# ---- cancellation -------------------------------------------------------------------------------------------
async def test_cancellation_deletes_partial_file(settings, router, dl_dir):
    state = make_state(settings, router)
    started = asyncio.Event()
    data = body_for("geojson", 50_000)

    async def wait_forever():
        started.set()
        await asyncio.Event().wait()

    router.get(DL17).mock(return_value=response(data, stream=chunked(data, 5000, after_first=wait_forever)))

    async def run():
        budget = RequestBudget(60)
        with budget_scope(budget):
            return await P.download_layer_impl(state, CallContext(budget=budget), layer=17, format="geojson",
                                               mode="save", max_mb=None)

    task = asyncio.create_task(run())
    await asyncio.wait_for(started.wait(), 5)
    await asyncio.sleep(0)
    parts = [n for n in listing(dl_dir) if n.endswith(".part")]
    assert len(parts) == 1  # the first chunk was written to the temp file
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert listing(dl_dir) == []
    await state.client.aclose()


# ---- quota ------------------------------------------------------------------------------------------------
class Clock:
    def __init__(self, t: float = 1_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def test_quota_ten_per_hour(tmp_path):
    clock = Clock()
    q = SaveQuota(tmp_path, clock=clock)
    assert q.shared
    for _ in range(10):
        q.take()
        clock.t += 60
    with pytest.raises(Exception) as ei:
        q.take()
    err = ei.value
    assert err.code == "local_quota_exceeded" and err.details["limit"] == 10
    assert err.details["retry_after_s"] == 3600 - 600
    assert 'mode="link"' in err.hint
    clock.t += 3600 - 600 + 1
    q.take()  # the oldest attempt left the window
    assert stat.S_IMODE(os.stat(tmp_path / QUOTA_NAME).st_mode) == 0o600


def test_quota_shared_across_instances(tmp_path):
    clock = Clock()
    a = SaveQuota(tmp_path, clock=clock)
    b = SaveQuota(tmp_path, clock=clock)
    for i in range(10):
        (a if i % 2 else b).take()
    for q in (a, b):
        with pytest.raises(Exception) as ei:
            q.take()
        assert ei.value.code == "local_quota_exceeded"
    stored = json.loads((tmp_path / QUOTA_NAME).read_text())
    assert set(stored) == {"saves"} and len(stored["saves"]) == 10  # timestamps only


def test_quota_corrupt_file_and_clock_jump(tmp_path):
    clock = Clock()
    (tmp_path / QUOTA_NAME).write_text("not json")
    q = SaveQuota(tmp_path, clock=clock)
    q.take()
    (tmp_path / QUOTA_NAME).write_text(json.dumps({"saves": [clock.t + 10_000] * 20}))
    q.take()  # stamps from the future are dropped


def test_quota_transient_lock_failure_keeps_the_count(tmp_path, monkeypatch):
    """One failing flock must not hand the process a fresh allowance, nor latch per-process mode."""
    import envirodata_mcp.safety.quotas as Q

    clock = Clock()
    a = SaveQuota(tmp_path, clock=clock)
    for _ in range(10):
        a.take()
        clock.t += 1
    real_flock = Q.fcntl.flock
    fails = {"n": 0}

    def flaky(fd, op):
        if op == Q.fcntl.LOCK_EX and fails["n"] > 0:
            fails["n"] -= 1
            raise OSError("synthetic transient failure")
        return real_flock(fd, op)

    monkeypatch.setattr(Q.fcntl, "flock", flaky)
    for q in (a, SaveQuota(tmp_path, clock=clock)):  # one that read the file before, and a fresh one
        fails["n"] = 1
        with pytest.raises(Exception) as ei:
            q.take()
        assert ei.value.code == "local_quota_exceeded"
        assert not q.shared
        with pytest.raises(Exception):  # retries the shared file: still exhausted
            q.take()
        assert q.shared

    # A save counted while the file was unavailable is merged back into the shared file.
    b = SaveQuota(tmp_path, clock=clock, limit=12)
    fails["n"] = 1
    b.take()  # fallback: 10 known + 1
    b.take()  # shared again: the fallback save is written too
    assert len(json.loads((tmp_path / QUOTA_NAME).read_text())["saves"]) == 12


def test_quota_falls_back_per_process(tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    q = SaveQuota(blocker / "sub", clock=Clock(), limit=2)
    assert not q.shared
    q.take()
    q.take()
    with pytest.raises(Exception):
        q.take()


async def test_quota_exceeded_through_the_tool(settings, router, dl_dir):
    settings.cache_dir.mkdir(parents=True, exist_ok=True)
    import time

    now = time.time()
    (settings.cache_dir / QUOTA_NAME).write_text(json.dumps({"saves": [now - 10 * i for i in range(10)]}))
    srv = build_server(settings, state=make_state(settings, router))
    route = router.get(DL17).mock(return_value=response(body_for("geojson")))
    out, err = await call(srv, save_args())
    assert err and out["error"]["code"] == "local_quota_exceeded"
    assert route.call_count == 0
    # Link mode is not limited.
    out, err = await call(srv, {"layer": 17})
    assert not err and out["mode"] == "link"


async def test_failed_attempts_count_toward_the_quota(settings, router, dl_dir):
    srv = build_server(settings, state=make_state(settings, router))
    router.get(DL17).mock(side_effect=lambda req: httpx.Response(403, headers={"content-type": "text/html"},
                                                                 content=b"<p>blocked</p>"))
    for _ in range(10):
        out, err = await call(srv, save_args())
        assert out["error"]["code"] == "download_blocked"
    out, err = await call(srv, save_args())
    assert out["error"]["code"] == "local_quota_exceeded"


# ---- logging and link mode ------------------------------------------------------------------------------------
async def test_logs_carry_no_paths_or_query_strings(srv, router, dl_dir, caplog):
    caplog.set_level(logging.DEBUG)
    router.get(DL17).mock(return_value=response(body_for("geojson"), filename="../../secret-name.geojson"))
    out, err = await call(srv, save_args())
    assert not err
    text = caplog.text
    assert "/data/download/layer/{id}" in text
    assert "format=" not in text and str(dl_dir) not in text and "secret-name" not in text
    assert "syn_air_sites.geojson" not in text


async def test_link_mode_unchanged(srv, router, dl_dir):
    route = router.get(DL17).mock(return_value=response(body_for("geojson")))
    out, err = await call(srv, {"layer": 17, "format": "shp"})
    assert not err and out["mode"] == "link"
    assert out["url"] == f"{ORIGIN}/data/download/layer/17?format=shp"
    assert "path" not in out and route.call_count == 0
    assert not dl_dir.exists()
