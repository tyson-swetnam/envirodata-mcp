"""download_project_file (design §6, §9.2; M2) and allowlist row 21 (design §3.1, interim rule).

Every response is respx-mocked; bodies are synthetic and generated here. Credentials are obviously
fake. Files are written under tmp_path only.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import zipfile
from urllib.parse import urlsplit

import httpx
import pytest
from mcp import Client

from envirodata_mcp import PRODUCTION_ORIGIN
from envirodata_mcp.client.allowlist import ENTRIES, PROJECT_FILE_TEMPLATE, check_request
from envirodata_mcp.client.errors import EnviroDataError
from envirodata_mcp.client.http import project_file_path
from envirodata_mcp.client.session import ACCOUNT_TIERS
from envirodata_mcp.client.throttle import NullThrottle
from envirodata_mcp.config import load_settings
from envirodata_mcp.logging_setup import configure_logging
from envirodata_mcp.safety.disclaimer import CAVEAT, DISCLAIMER, TERMS_URL, UNTRUSTED_SENTENCE
from envirodata_mcp.safety.quotas import SaveQuota
from envirodata_mcp.server import DESC, EXTRA_NOTES, SPEC_DESC, build_server, build_state
from envirodata_mcp.tools import project_files as PF
from tests.conftest import ORIGIN, make_state
from tests.unit.test_session import (
    COOKIE_VALUE,
    FAKE_EMAIL,
    FAKE_PASS,
    FAKE_USER,
    LOGIN,
    PROJECTS,
    TO_LOGIN,
    FakeClock,
    login_ok,
)
from tests.unit.test_tool_descriptions import _spec_descriptions

ME = 42
PID = 7
DETAIL = f"{ORIGIN}/projects/{PID}/detail"
FILE_PATH = f"/projects/{PID}/files/11/download"
FILE_URL = ORIGIN + FILE_PATH
DL17 = f"{ORIGIN}/data/download/layer/17"


def pdf_bytes(size: int = 5000) -> bytes:
    return b"%PDF-1.4\n% synthetic: true\n" + b"x" * size + b"\n%%EOF\n"


def zip_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("synthetic.txt", "synthetic: true\n" + "x" * 3000)
    return buf.getvalue()


def file_entry(fid=11, file_type="pdf", file_name="Synthetic_project_2026-01-01.pdf", url=FILE_URL, **extra):
    e = {"id": fid, "file_type": file_type, "file_name": file_name, "download_url": url, "deletable": False}
    e.update(extra)
    return e


def detail_body(files=None, revisions=None):
    """A /projects/{id}/detail body in the JS-inferred shape (auth §4.1, §5), synthetic."""
    return {
        "synthetic": True,
        "title": "Synthetic project",
        "description": f"Contact {FAKE_EMAIL}",
        "geometry": None,
        "status": "done",
        "can_edit": True,
        "owner": {"id": ME, "username": FAKE_USER, "email": FAKE_EMAIL},
        "files": [file_entry()] if files is None else files,
        "revisions": revisions or [],
    }


def file_response(data: bytes, ctype: str = "application/pdf", *, status: int = 200, length: int | bool = True,
                  **headers) -> httpx.Response:
    h = {"content-type": ctype, **headers}
    if length is True:
        h["content-length"] = str(len(data))
    elif length is not False:
        h["content-length"] = str(length)
    return httpx.Response(status, headers=h, content=data)


@pytest.fixture
def auth_settings(env):
    return load_settings({**env, "ENVIRODATA_USERNAME": FAKE_USER, "ENVIRODATA_PASSWORD": FAKE_PASS})


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def login(router):
    return router.post(LOGIN).mock(return_value=login_ok(uid=ME))


@pytest.fixture
def state(auth_settings, router, clock):
    return make_state(auth_settings, router, clock=clock)


@pytest.fixture
def srv(auth_settings, state, login):
    return build_server(auth_settings, state=state)


@pytest.fixture
def dl_dir(auth_settings):
    return auth_settings.download_dir


def listing(d) -> list[str]:
    return sorted(os.listdir(d)) if os.path.isdir(d) else []


async def call(srv, args):
    async with Client(srv) as c:
        res = await c.call_tool("download_project_file", args)
    assert res.structured_content is not None, res.content[0].text
    if not res.is_error:
        assert json.loads(res.content[0].text) == res.structured_content
    return res.structured_content, res.is_error


def mock_detail(router, body=None, pid=PID):
    return router.get(f"{ORIGIN}/projects/{pid}/detail").mock(
        return_value=httpx.Response(200, json=detail_body() if body is None else body))


# ---- allowlist row 21 (interim rule) ----------------------------------------------------------------
def test_row_21_is_listed_as_account_get():
    rows = {e.row: e for e in ENTRIES}
    e = rows[21]
    assert (e.method, e.template, e.tier, e.project_scoped) == ("GET", PROJECT_FILE_TEMPLATE, "account", True)
    assert sorted(rows) == list(range(1, 29))


@pytest.mark.parametrize("path", [
    "/projects/7/files/11/download", "/projects/7/files/11", "/projects/7/download/11",
    "/projects/7/outputs/report.pdf", "/projects/7/a/b/c/d",
])
def test_row_21_matches_only_the_requested_project(path):
    m = check_request("GET", path, {}, enabled_tiers=ACCOUNT_TIERS, project_id=7)
    assert m.entry.row == 21
    for other in (None, 8, 70):
        with pytest.raises(EnviroDataError) as ei:
            check_request("GET", path, {}, enabled_tiers=ACCOUNT_TIERS, project_id=other)
        assert ei.value.code == "forbidden_by_policy"


@pytest.mark.parametrize("path", [
    "/projects/7/update", "/projects/7/revise", "/projects/7/shares", "/projects/7/shares/3",
    "/projects/7/files/upload", "/projects/7/revisions/1/requeue", "/projects/7/files/11/delete",
    "/projects/7/a/b/c/d/e", "/projects/7/files/11/", "/projects/7/", "/projects/7/.hidden",
    "/projects/7/files/-x", "/projects/007/files/11",
    # Compound action words inside a segment (auth §4.3 observed /projects/{id}/transfer-ownership).
    "/projects/7/transfer-ownership", "/projects/7/TRANSFER-OWNERSHIP", "/projects/7/delete-file",
    "/projects/7/remove_file", "/projects/7/share_users", "/projects/7/search_users", "/projects/7/members",
    "/projects/7/files/11/transfer.ownership", "/projects/7/users", "/projects/7/files/11/update-status",
])
def test_row_21_refuses_other_project_endpoints_and_shapes(path):
    # No row at all may match (row 21 excludes them, and no other GET row covers them).
    with pytest.raises(EnviroDataError) as ei:
        check_request("GET", path, {}, enabled_tiers=ACCOUNT_TIERS, project_id=7)
    assert ei.value.code == "forbidden_by_policy"


def test_row_21_detail_matches_row_17_not_21():
    assert check_request("GET", "/projects/7/detail", {}, enabled_tiers=ACCOUNT_TIERS, project_id=7).entry.row == 17


@pytest.mark.parametrize("method", ["POST", "DELETE", "PATCH", "PUT", "HEAD"])
def test_row_21_is_get_only(method):
    with pytest.raises(EnviroDataError):
        check_request(method, "/projects/7/files/11", {}, enabled_tiers=ACCOUNT_TIERS, project_id=7)


def test_row_21_needs_the_account_tier_and_no_query():
    with pytest.raises(EnviroDataError):
        check_request("GET", "/projects/7/files/11", {}, enabled_tiers=frozenset({"public"}), project_id=7)
    with pytest.raises(EnviroDataError):
        check_request("GET", "/projects/7/files/11", {"token": "x"}, enabled_tiers=ACCOUNT_TIERS, project_id=7)


@pytest.mark.parametrize("url,expected", [
    (FILE_URL, FILE_PATH),
    ("http://envirodata-nm.unm.edu/projects/7/files/11/download", FILE_PATH),  # http -> https
    ("https://envirodata-nm.unm.edu:443/projects/7/files/11/download", FILE_PATH),
    ("/projects/7/files/11/download", FILE_PATH),  # path-absolute: resolved against the origin
    (FILE_URL + "#page=2", FILE_PATH),  # the fragment is never sent
])
def test_project_file_path_accepts(url, expected):
    assert project_file_path(url, PRODUCTION_ORIGIN, 7, enabled_tiers=ACCOUNT_TIERS) == expected


@pytest.mark.parametrize("url", [
    "https://elsewhere.example.invalid/projects/7/files/11/download",
    "https://envirodata-nm.unm.edu.example.invalid/projects/7/files/11",
    "https://envirodata-nm.unm.edu:8443/projects/7/files/11",
    "http://envirodata-nm.unm.edu:80/projects/7/files/11",
    "//elsewhere.example.invalid/projects/7/files/11",
    "ftp://envirodata-nm.unm.edu/projects/7/files/11",
    "https://user:pw@envirodata-nm.unm.edu/projects/7/files/11",
    "https://envirodata-nm.unm.edu/projects/8/files/11/download",  # another project
    "https://envirodata-nm.unm.edu/projects/7/detail",  # another row
    "https://envirodata-nm.unm.edu/projects/7/shares",  # deny-list
    "https://envirodata-nm.unm.edu/projects/7/transfer-ownership",  # deny-list and action words
    "https://envirodata-nm.unm.edu/projects/7/files/11/delete-file",
    "https://envirodata-nm.unm.edu/projects/search-users",
    "https://envirodata-nm.unm.edu/data/download/layer/17",  # a public row, not row 21
    "https://envirodata-nm.unm.edu/projects/7/files/11/download?token=abc",
    "https://envirodata-nm.unm.edu/projects/7/files/11/download?",
    "https://envirodata-nm.unm.edu/projects/7/files/%2E%2E/detail",
    "https://envirodata-nm.unm.edu/projects/7/files/../../8/files/11",
    "https://envirodata-nm.unm.edu//projects/7/files/11",
    "https://envirodata-nm.unm.edu/projects/7/files/My%20Report.pdf",
    "projects/7/files/11",
    "javascript:alert(1)",
    "",
    "https://envirodata-nm.unm.edu/" + "a" * 2100,
])
def test_project_file_path_refuses(url):
    with pytest.raises(EnviroDataError) as ei:
        project_file_path(url, PRODUCTION_ORIGIN, 7, enabled_tiers=ACCOUNT_TIERS)
    err = ei.value
    assert err.code == "unsafe_url"
    # The URL is never echoed: not whole, and not its path or query either.
    blob = json.dumps(err.to_dict())
    if url:
        assert url not in blob
        try:
            parts = urlsplit(url)
        except ValueError:
            parts = None
        if parts is not None:
            for piece in (parts.path, parts.query, parts.netloc):
                if piece and piece != "/":
                    assert piece not in blob, piece


# ---- registration ------------------------------------------------------------------------------------
def test_description_verbatim_from_design():
    spec = _spec_descriptions()
    assert SPEC_DESC["download_project_file"] == spec["download_project_file"]
    assert DESC["download_project_file"] == spec["download_project_file"] + " " + EXTRA_NOTES["download_project_file"]
    assert EXTRA_NOTES["download_project_file"].startswith(UNTRUSTED_SENTENCE)
    assert "explicitly" in EXTRA_NOTES["download_project_file"]


async def test_registered_with_local_write_annotation(srv, router):
    async with Client(srv) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
    t = tools["download_project_file"]
    assert t.description == DESC["download_project_file"]
    a = t.annotations
    assert a.read_only_hint is False and a.destructive_hint is False and a.open_world_hint is True
    assert a.idempotent_hint is False
    assert a == tools["download_layer"].annotations
    props = t.input_schema["properties"]
    assert set(props) == {"project_id", "file_id", "max_mb"} and set(t.input_schema["required"]) == {
        "project_id", "file_id"}
    assert {"path", "bytes", "sha256", "content_type", "file_type", "file_name", "provenance_sidecar",
            "meta"} <= set(t.output_schema["properties"])
    assert len(router.calls) == 0


@pytest.mark.parametrize("extra", [{}, {"ENVIRODATA_TESTING": "1", "ENVIRODATA_USERNAME": FAKE_USER,
                                        "ENVIRODATA_PASSWORD": FAKE_PASS}])
async def test_absent_without_credentials_or_in_testing_mode(env, router, extra):
    s = load_settings({**env, **extra})
    async with Client(build_server(s, state=build_state(s, throttle=NullThrottle()))) as c:
        names = {t.name for t in (await c.list_tools()).tools}
    assert "download_project_file" not in names and "whoami" in names


async def test_impl_without_session_is_auth_required(settings, router):
    st = make_state(settings, router)
    from envirodata_mcp.client.budget import RequestBudget
    from envirodata_mcp.safety.provenance import CallContext

    with pytest.raises(EnviroDataError) as ei:
        await PF.download_project_file_impl(st, CallContext(budget=RequestBudget(10)), project_id=7, file_id=11)
    assert ei.value.code == "auth_required" and len(router.calls) == 0


# ---- happy paths -------------------------------------------------------------------------------------
async def test_pdf_saved_with_sidecar(srv, router, login, dl_dir):
    mock_detail(router)
    data = pdf_bytes()
    route = router.get(FILE_URL).mock(return_value=file_response(data))
    out, err = await call(srv, {"project_id": PID, "file_id": 11})
    assert not err, out
    name = "Synthetic_project_2026-01-01.pdf"
    assert out["path"] == os.path.join(os.path.realpath(dl_dir), name)
    assert out["file_name"] == name and out["file_type"] == "pdf" and out["content_type"] == "application/pdf"
    assert out["bytes"] == len(data) and out["sha256"] == hashlib.sha256(data).hexdigest()
    assert out["provenance_sidecar"] == out["path"] + ".provenance.json"
    assert out["project_id"] == PID and out["file_id"] == 11 and out["content_verified"] is True
    assert out["untrusted_text"] == {"file_name": name}
    assert out["caveat"] == CAVEAT and out["meta"]["disclaimer"] == DISCLAIMER and "redistribut" in out["note"]
    assert out["meta"]["endpoints"] == ["/projects/{id}/detail", PROJECT_FILE_TEMPLATE]
    assert out["meta"]["requests"] == 3  # login, detail, file
    assert not out["meta"]["warnings"]
    with open(out["path"], "rb") as fh:
        assert fh.read() == data
    assert listing(dl_dir) == sorted([name, name + ".provenance.json"])
    # The file is fetched with the session cookie, one GET, no compression.
    req = route.calls[0].request
    assert req.method == "GET" and COOKIE_VALUE in req.headers.get("cookie", "")
    assert req.headers["accept-encoding"] == "identity"
    assert login.call_count == 1
    # No identity, title, URL or e-mail in the result.
    text = json.dumps(out)
    for needle in (FAKE_USER, FAKE_EMAIL, COOKIE_VALUE, "download_url", "/files/11", "Synthetic project",
                   '"owner"', '"user', '"you"', "[user-"):
        assert needle not in text, needle


async def test_sidecar_contents_have_no_identity(srv, router, dl_dir):
    mock_detail(router)
    data = pdf_bytes()
    router.get(FILE_URL).mock(return_value=file_response(data))
    out, err = await call(srv, {"project_id": PID, "file_id": 11})
    assert not err, out
    with open(out["provenance_sidecar"], encoding="utf-8") as fh:
        raw = fh.read()
    doc = json.loads(raw)
    assert set(doc) == {"file", "project", "project_file", "source", "endpoints", "retrieved_at", "bytes",
                        "sha256", "content_type", "content_verified", "caveat", "disclaimer", "terms_url",
                        "use_note", "contact", "generator"}
    assert doc["project"] == {"id": PID}
    assert doc["project_file"] == {"id": 11, "file_type": "pdf", "file_name": "Synthetic_project_2026-01-01.pdf"}
    assert doc["file"] == os.path.basename(out["path"]) and doc["bytes"] == len(data)
    assert doc["sha256"] == hashlib.sha256(data).hexdigest() and doc["content_type"] == "application/pdf"
    assert doc["terms_url"] == TERMS_URL and doc["disclaimer"] == DISCLAIMER and doc["retrieved_at"].endswith("Z")
    for needle in (FAKE_USER, FAKE_EMAIL, COOKIE_VALUE, '"you"', '"user', '"owner"', "[user-", "Synthetic project",
                   "download_url", "/files/11", '"42"', ": 42"):
        assert needle not in raw, needle


async def test_http_link_is_rewritten_to_https(srv, router, dl_dir):
    mock_detail(router, detail_body(files=[file_entry(url="http://envirodata-nm.unm.edu" + FILE_PATH)]))
    route = router.get(FILE_URL).mock(return_value=file_response(pdf_bytes()))
    out, err = await call(srv, {"project_id": PID, "file_id": 11})
    assert not err, out
    assert route.calls[0].request.url.scheme == "https"


async def test_relative_link_and_file_found_in_a_revision(srv, router, dl_dir):
    rev = {"revision_number": 1, "status": "done",
           "files": [file_entry(fid=21, file_type="shapefile", file_name="aoi outputs.zip",
                                url="/projects/7/files/21/download")]}
    mock_detail(router, detail_body(files=[], revisions=[rev]))
    data = zip_bytes()
    router.get(f"{ORIGIN}/projects/7/files/21/download").mock(
        return_value=file_response(data, "application/zip"))
    out, err = await call(srv, {"project_id": PID, "file_id": 21})
    assert not err, out
    assert out["file_name"] == "aoi_outputs.zip" and out["file_type"] == "shapefile"
    with zipfile.ZipFile(out["path"]) as z:
        assert z.namelist() == ["synthetic.txt"]


async def test_kmz_and_csv_checks(srv, router, dl_dir):
    files = [file_entry(fid=31, file_type="kmz", file_name="outputs.kmz", url=f"{ORIGIN}/projects/7/files/31"),
             file_entry(fid=32, file_type="csv", file_name="attributes_export.csv",
                        url=f"{ORIGIN}/projects/7/files/32")]
    mock_detail(router, detail_body(files=files))
    router.get(f"{ORIGIN}/projects/7/files/31").mock(
        return_value=file_response(zip_bytes(), "application/octet-stream"))
    csv = b"\xef\xbb\xbfid,name\n1,synthetic\n"
    router.get(f"{ORIGIN}/projects/7/files/32").mock(return_value=file_response(csv, "text/csv; charset=utf-8"))
    out, err = await call(srv, {"project_id": PID, "file_id": 31})
    assert not err and out["file_name"] == "outputs.kmz" and out["content_type"] == "application/octet-stream"
    out, err = await call(srv, {"project_id": PID, "file_id": 32})
    assert not err and out["file_name"] == "attributes_export.csv" and out["content_type"] == "text/csv"


async def test_document_is_saved_with_a_warning(srv, router, dl_dir):
    files = [file_entry(fid=41, file_type="document", file_name="../../notes.docx",
                        url=f"{ORIGIN}/projects/7/files/41"),
             file_entry(fid=42, file_type=None, file_name="weird.exe", url=f"{ORIGIN}/projects/7/files/42")]
    mock_detail(router, detail_body(files=files))
    router.get(f"{ORIGIN}/projects/7/files/41").mock(return_value=file_response(b"PK\x03\x04synthetic", "x/y"))
    router.get(f"{ORIGIN}/projects/7/files/42").mock(return_value=file_response(b"MZsynthetic", "bad type!"))
    out, err = await call(srv, {"project_id": PID, "file_id": 41})
    assert not err, out
    assert out["file_name"] == "notes.docx" and out["content_verified"] is False
    assert any("could not be verified" in w for w in out["meta"]["warnings"])
    with open(out["provenance_sidecar"], encoding="utf-8") as fh:
        assert json.load(fh)["content_verified"] is False
    out, err = await call(srv, {"project_id": PID, "file_id": 42})
    assert not err and out["file_name"] == "weird.bin" and out["content_type"] == "unknown"


async def test_existing_file_is_never_overwritten(srv, router, dl_dir):
    mock_detail(router)
    router.get(FILE_URL).mock(side_effect=lambda req: file_response(pdf_bytes()))
    first, err = await call(srv, {"project_id": PID, "file_id": 11})
    assert not err
    second, err = await call(srv, {"project_id": PID, "file_id": 11})
    assert not err
    assert os.path.basename(second["path"]) == "Synthetic_project_2026-01-01-1.pdf"
    assert len(listing(dl_dir)) == 4


# ---- refusals before the file request ----------------------------------------------------------------
async def test_missing_file_id_is_not_found(srv, router, dl_dir, auth_settings):
    mock_detail(router)
    out, err = await call(srv, {"project_id": PID, "file_id": 99})
    assert err and out["error"]["code"] == "not_found" and "get_project" in out["error"]["hint"]
    assert [c.request.url.path for c in router.calls] == ["/auth/login", f"/projects/{PID}/detail"]
    assert listing(dl_dir) == []
    assert not (auth_settings.cache_dir / "save_quota.json").exists()


async def test_missing_project_is_not_found(srv, router):
    router.get(f"{ORIGIN}/projects/999999/detail").mock(
        return_value=httpx.Response(404, json={"error": "Project not found"}))
    out, err = await call(srv, {"project_id": 999999, "file_id": 1})
    assert err and out["error"]["code"] == "not_found"


@pytest.mark.parametrize("url", [
    "https://elsewhere.example.invalid/projects/7/files/11/download",
    f"{ORIGIN}/projects/8/files/11/download",
    f"{ORIGIN}/projects/7/detail",
    f"{ORIGIN}/projects/7/shares",
    f"{ORIGIN}/projects/7/files/11/download?redirect=https://elsewhere.example.invalid/",
    f"{ORIGIN}/data/download/layer/17",
    None,
])
async def test_unsafe_link_is_refused_without_a_request(srv, router, dl_dir, auth_settings, url):
    entry = file_entry(url=url) if url is not None else {"id": 11, "file_type": "pdf", "file_name": "a.pdf"}
    mock_detail(router, detail_body(files=[entry]))
    catch_all = router.route(host="elsewhere.example.invalid").mock(return_value=file_response(pdf_bytes()))
    other = router.get(url__regex=r".*/projects/(8|7/files|7/shares).*").mock(return_value=file_response(pdf_bytes()))
    out, err = await call(srv, {"project_id": PID, "file_id": 11})
    assert err and out["error"]["code"] == "unsafe_url", out
    assert catch_all.call_count == 0 and other.call_count == 0
    assert [c.request.url.path for c in router.calls] == ["/auth/login", f"/projects/{PID}/detail"]
    assert "elsewhere" not in json.dumps(out) and "/projects/8" not in json.dumps(out)
    assert listing(dl_dir) == [] and not (auth_settings.cache_dir / "save_quota.json").exists()


async def test_bad_arguments(srv, router):
    out, err = await call(srv, {"project_id": 0, "file_id": 11})
    assert err and out["error"]["code"] == "invalid_input"
    out, err = await call(srv, {"project_id": PID, "file_id": 11, "max_mb": 5000})
    assert err and out["error"]["code"] == "invalid_input"
    assert len(router.calls) == 0


# ---- upstream behaviour --------------------------------------------------------------------------------
async def test_redirect_is_not_followed(srv, router, dl_dir):
    mock_detail(router)
    router.get(FILE_URL).mock(return_value=httpx.Response(302, headers={"location": "/static/elsewhere.pdf"}))
    target = router.get(f"{ORIGIN}/static/elsewhere.pdf").mock(return_value=file_response(pdf_bytes()))
    out, err = await call(srv, {"project_id": PID, "file_id": 11})
    assert err and out["error"]["code"] == "unexpected_redirect"
    assert target.call_count == 0 and listing(dl_dir) == []


async def test_html_login_page_probes_then_relogs_in(auth_settings, state, router, login, clock, dl_dir):
    srv = build_server(auth_settings, state=state)
    mock_detail(router)
    html = httpx.Response(200, text="<!DOCTYPE html><html><body>Please log in</body></html>",
                          headers={"content-type": "text/html; charset=utf-8"})
    data = pdf_bytes()
    route = router.get(FILE_URL).mock(side_effect=[html, file_response(data)])
    probe = router.get(PROJECTS).mock(return_value=httpx.Response(302, headers=TO_LOGIN))
    await state.session.ensure_login()
    clock.advance(3600)
    out, err = await call(srv, {"project_id": PID, "file_id": 11})
    assert not err, out
    assert probe.call_count == 1 and login.call_count == 2 and route.call_count == 2
    with open(out["path"], "rb") as fh:
        assert fh.read() == data


async def test_html_with_live_session_is_an_error_and_nothing_is_saved(srv, router, dl_dir):
    mock_detail(router)
    router.get(FILE_URL).mock(return_value=httpx.Response(
        200, text="<html><p>Contact someone@example.invalid</p></html>", headers={"content-type": "text/html"}))
    probe = router.get(PROJECTS).mock(return_value=httpx.Response(200, json=[]))
    out, err = await call(srv, {"project_id": PID, "file_id": 11})
    assert err and out["error"]["code"] == "upstream_error"
    assert probe.call_count == 1 and listing(dl_dir) == []
    assert FAKE_EMAIL not in json.dumps(out)


async def test_403_probes_and_stands_when_session_alive(srv, router, dl_dir):
    mock_detail(router)
    router.get(FILE_URL).mock(return_value=httpx.Response(403, json={"error": "Forbidden"}))
    probe = router.get(PROJECTS).mock(return_value=httpx.Response(200, json=[]))
    out, err = await call(srv, {"project_id": PID, "file_id": 11})
    assert err and out["error"]["code"] == "forbidden" and probe.call_count == 1


async def test_302_to_login_relogs_in_and_retries(auth_settings, state, router, login, clock, dl_dir):
    srv = build_server(auth_settings, state=state)
    mock_detail(router)
    route = router.get(FILE_URL).mock(side_effect=[httpx.Response(302, headers=TO_LOGIN),
                                                   file_response(pdf_bytes())])
    await state.session.ensure_login()
    clock.advance(3600)
    out, err = await call(srv, {"project_id": PID, "file_id": 11})
    assert not err, out
    assert login.call_count == 2 and route.call_count == 2


@pytest.mark.parametrize("ftype,body,ctype", [
    ("pdf", b"PK\x03\x04 not a pdf", "application/pdf"),
    ("report_pdf", b"<!DOCTYPE html><html>no</html>", "application/pdf"),
    ("shapefile", b"%PDF-1.4 synthetic", "application/zip"),
    ("kmz", b"<?xml version='1.0'?><kml/>", "application/vnd.google-earth.kmz"),
    ("csv", b"id,name\n1,\x00\x00\n", "text/csv"),
    ("csv", b"<html><body>login</body></html>", "text/csv"),
    ("document", b"  <!doctype html><html>login</html>", "application/octet-stream"),
    # An API answer (possibly about other users) is never saved as an unverified file.
    ("document", b'{"users": [], "synthetic": true}', "application/json"),
    (None, b'{"error": "synthetic"}', "application/problem+json"),
    # csv has no signature check, so a JSON answer would pass its text check: refused by type.
    ("csv", b'{"users": [], "synthetic": true}', "application/json"),
    ("csv", b'[{"synthetic": true}]', "application/vnd.api+json"),
])
async def test_content_mismatch_is_refused_and_nothing_left(srv, router, dl_dir, ftype, body, ctype):
    mock_detail(router, detail_body(files=[file_entry(file_type=ftype, file_name="x.bin")]))
    router.get(FILE_URL).mock(return_value=file_response(body, ctype))
    out, err = await call(srv, {"project_id": PID, "file_id": 11})
    assert err and out["error"]["code"] == "upstream_error", out
    assert listing(dl_dir) == []


async def test_too_large_and_short_bodies(srv, router, dl_dir):
    mock_detail(router)
    route = router.get(FILE_URL).mock(return_value=file_response(pdf_bytes(), length=5 * 1024 * 1024))
    out, err = await call(srv, {"project_id": PID, "file_id": 11, "max_mb": 1})
    assert err and out["error"]["code"] == "too_large" and out["error"]["retryable"] is False
    route.mock(return_value=file_response(pdf_bytes(2 * 1024 * 1024), length=False))
    out, err = await call(srv, {"project_id": PID, "file_id": 11, "max_mb": 1})
    assert err and out["error"]["code"] == "too_large"
    data = pdf_bytes()
    route.mock(return_value=file_response(data, length=len(data) + 10))
    out, err = await call(srv, {"project_id": PID, "file_id": 11})
    assert err and out["error"]["code"] == "upstream_error"
    route.mock(return_value=file_response(b"", length=False))
    out, err = await call(srv, {"project_id": PID, "file_id": 11})
    assert err and out["error"]["code"] == "empty_response"
    assert listing(dl_dir) == []


# ---- quota shared with download_layer -------------------------------------------------------------
async def test_save_quota_is_shared_with_download_layer(srv, router, dl_dir, auth_settings):
    q = SaveQuota(auth_settings.cache_dir)
    for _ in range(9):
        q.take()
    mock_detail(router)
    file_route = router.get(FILE_URL).mock(return_value=file_response(pdf_bytes()))
    layer_route = router.get(DL17).mock(return_value=file_response(b'{"synthetic": true}', "application/json"))
    out, err = await call(srv, {"project_id": PID, "file_id": 11})
    assert not err, out  # the 10th save of the hour
    async with Client(srv) as c:
        res = await c.call_tool("download_layer", {"layer": 17, "mode": "save"})
    assert res.is_error and res.structured_content["error"]["code"] == "local_quota_exceeded"
    assert layer_route.call_count == 0
    out, err = await call(srv, {"project_id": PID, "file_id": 11})
    assert err and out["error"]["code"] == "local_quota_exceeded"
    assert "projects page" in out["error"]["hint"] and "mode=" not in out["error"]["hint"]
    assert file_route.call_count == 1


async def test_failed_attempt_counts_toward_the_quota(srv, router, auth_settings):
    mock_detail(router)
    router.get(FILE_URL).mock(return_value=file_response(b"not a pdf at all", "application/pdf"))
    out, err = await call(srv, {"project_id": PID, "file_id": 11})
    assert err and out["error"]["code"] == "upstream_error"
    saves = json.loads((auth_settings.cache_dir / "save_quota.json").read_text())["saves"]
    assert len(saves) == 1


# ---- logging --------------------------------------------------------------------------------------
async def test_logs_carry_no_identity_name_or_url(srv, router, caplog):
    configure_logging("DEBUG")
    root = logging.getLogger()
    root.addHandler(caplog.handler)
    caplog.handler.setLevel(logging.DEBUG)
    try:
        mock_detail(router)
        router.get(FILE_URL).mock(return_value=file_response(pdf_bytes()))
        out, err = await call(srv, {"project_id": PID, "file_id": 11})
        assert not err
    finally:
        root.removeHandler(caplog.handler)
    text = caplog.text
    assert "GET /projects/{id}/{file_path} 200" in text
    for needle in (FAKE_USER, FAKE_PASS, FAKE_EMAIL, COOKIE_VALUE, "Synthetic_project", "/files/11", "session="):
        assert needle not in text, needle


# ---- request estimate counts a pending login (design §2.5: refused calls take no quota) ------------
async def test_estimate_counts_pending_login_before_quota(env, router, clock, dl_dir):
    s = load_settings({**env, "ENVIRODATA_USERNAME": FAKE_USER, "ENVIRODATA_PASSWORD": FAKE_PASS,
                       "ENVIRODATA_MAX_REQUESTS_PER_CALL": "2"})
    st = make_state(s, router, clock=clock)
    srv = build_server(s, state=st)
    login = router.post(LOGIN).mock(return_value=login_ok(uid=ME))
    detail = mock_detail(router)
    route = router.get(FILE_URL).mock(return_value=file_response(pdf_bytes()))
    # Not logged in: login + detail + file = 3 > 2, refused before any request and before the quota.
    out, err = await call(srv, {"project_id": PID, "file_id": 11})
    assert err and out["error"]["code"] == "too_large", out
    assert out["error"]["details"]["estimated_requests"] == 3
    assert login.call_count == 0 and detail.call_count == 0 and route.call_count == 0
    assert listing(dl_dir) == [] and not (s.cache_dir / "save_quota.json").exists()
    # Logged in: detail + file = 2 fits.
    await st.session.ensure_login()
    out, err = await call(srv, {"project_id": PID, "file_id": 11})
    assert not err, out
    assert login.call_count == 1 and route.call_count == 1
