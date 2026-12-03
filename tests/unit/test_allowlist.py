"""Allowlist, path normalization and deny-list (design §3.1, §2.3)."""

from __future__ import annotations

import pytest

from envirodata_mcp.client.allowlist import ENTRIES, check_request, is_denied, normalize_path
from envirodata_mcp.client.errors import EnviroDataError

ALL_TIERS = frozenset({"public", "session", "account", "writes"})


@pytest.mark.parametrize(
    "method,path,query,template",
    [
        ("GET", "/", None, "/"),
        ("GET", "/explore/", None, "/explore/"),
        ("GET", "/ogc/layers", None, "/ogc/layers"),
        ("GET", "/data/x", {"group_id": "11"}, "/data/x"),
        ("GET", "/ogc/attributes/syn_air_sites", {"limit": "1"}, "/ogc/attributes/{table}"),
        ("GET", "/ogc/attributes/syn_air_sites/values", {"field": "county"}, "/ogc/attributes/{table}/values"),
        ("POST", "/ogc/identify", None, "/ogc/identify"),
        ("POST", "/ogc/geometry/syn_air_sites", None, "/ogc/geometry/{table}"),
        ("GET", "/explore/api/placename-search", {"q": "x"}, "/explore/api/placename-search"),
        ("GET", "/ogc/wms/syn_air_sites", {"REQUEST": "GetMap"}, "/ogc/wms/{table}"),
        ("GET", "/data/download/layer/17", {"format": "geojson"}, "/data/download/layer/{id}"),
        ("GET", "/projects/api/saved-maps/by-uuid/0f8fad5b-d9cb-469f-a165-70867728950e", None,
         "/projects/api/saved-maps/by-uuid/{uuid}"),
    ],
)
def test_public_rows_match(method, path, query, template):
    assert check_request(method, path, query).template == template


@pytest.mark.parametrize(
    "path",
    [
        "//projects/search-users",
        "/projects/search-users",
        "/projects/%73earch-users",
        "/ogc/attributes/syn%2Fvalues",
        "/ogc/attributes/syn_air_sites%2Fvalues",
        "/ogc/attributes/syn_air_sites/../../admin/",
        "/ogc/./layers",
        "/OGC/layers",
        "/ogc/layers/",
        "/explore",
        "/ogc//layers",
        "/ogc/layers%252F",
        "/ogc/attributes/syn\\x",
        "/ogc/attributes/syn\x00",
        "/data/list_uploads",
        "/auth/signup",
        "/auth/profile/edit",
        "/admin/",
        "/explore/api/external-service-check",
        "/projects/1/shares",
        "/ogc/attributes/SYN_UPPER",
    ],
)
def test_variants_rejected_before_io(path):
    with pytest.raises(EnviroDataError) as ei:
        check_request("GET", path, enabled_tiers=ALL_TIERS)
    assert ei.value.code == "forbidden_by_policy"


def test_method_must_match():
    with pytest.raises(EnviroDataError):
        check_request("GET", "/ogc/identify")
    with pytest.raises(EnviroDataError):
        check_request("HEAD", "/data/download/layer/17")


def test_tiers_off_in_m1a():
    for path, method in [("/auth/login", "POST"), ("/explore/api/user-projects", "GET"),
                         ("/projects/api/saved-maps", "POST")]:
        with pytest.raises(EnviroDataError) as ei:
            check_request(method, path)
        assert "tier" in ei.value.message


def test_query_checks():
    with pytest.raises(EnviroDataError):
        check_request("GET", "/data/x", {"group_id": "abc"})
    with pytest.raises(EnviroDataError):
        check_request("GET", "/data/x", {})
    with pytest.raises(EnviroDataError):
        check_request("GET", "/ogc/wms/syn_air_sites", {"REQUEST": "GetFeatureInfo"})


def test_table_must_be_known_when_validator_given():
    known = {"syn_air_sites"}.__contains__
    check_request("GET", "/ogc/attributes/syn_air_sites", known_table=known)
    with pytest.raises(EnviroDataError):
        check_request("GET", "/ogc/attributes/other_table", known_table=known)


def test_normalize_and_deny():
    assert normalize_path("/a//b/./c/../d/") == "/a/b/d/"
    assert is_denied("/projects/search-users")
    assert is_denied("/PROJECTS/SEARCH-USERS".lower())
    assert not is_denied("/ogc/layers")
    with pytest.raises(EnviroDataError):
        normalize_path("/a%2525")  # double encoding


def test_table_has_no_denied_template():
    for e in ENTRIES:
        assert not is_denied(e.template.replace("{table}", "t").replace("{id}", "1").replace("{uuid}", "u")
                             .replace("{job}", "j"))
