"""Client: budget, retries, redirects, URL policy, user agent (design §3.1)."""

from __future__ import annotations

import httpx
import pytest

from envirodata_mcp.client.budget import RequestBudget, budget_scope, catalog_scope
from envirodata_mcp.client.errors import BudgetExhausted, EnviroDataError
from envirodata_mcp.client.http import (
    USER_AGENT,
    EnviroDataClient,
    encode_query,
    request_line_length,
    safe_site_url,
)
from envirodata_mcp.client.retry import is_safe, with_retries
from envirodata_mcp.client.throttle import NullThrottle
from tests.conftest import ORIGIN


@pytest.fixture
def sleeps():
    return []


@pytest.fixture
def client(settings, sleeps):
    async def fake_sleep(s):
        sleeps.append(s)

    return EnviroDataClient(settings, throttle=NullThrottle(), sleep=fake_sleep)


def test_budget_estimate_before_io():
    b = RequestBudget(limit=5)
    with pytest.raises(EnviroDataError) as ei:
        b.check_estimate(6)
    assert ei.value.code == "too_large"
    assert b.used == 0
    b.check_estimate(5)


async def test_budget_estimate_too_large_makes_no_request(client, router):
    route = router.get(f"{ORIGIN}/ogc/layers").mock(return_value=httpx.Response(200, json={"layers": []}))
    b = RequestBudget(limit=2)
    with budget_scope(b), pytest.raises(EnviroDataError):
        b.check_estimate(3)
        await client.get_json("/ogc/layers")
    assert route.call_count == 0


async def test_hard_counter_stops_at_budget(client, router):
    route = router.get(f"{ORIGIN}/ogc/layers").mock(return_value=httpx.Response(200, json={"layers": []}))
    b = RequestBudget(limit=2)
    with budget_scope(b):
        await client.get_json("/ogc/layers")
        await client.get_json("/ogc/layers")
        with pytest.raises(BudgetExhausted):
            await client.get_json("/ogc/layers")
    assert route.call_count == 2
    assert b.used == 2


async def test_catalog_requests_counted_separately(client, router):
    router.get(f"{ORIGIN}/ogc/layers").mock(return_value=httpx.Response(200, json={"layers": []}))
    b = RequestBudget(limit=1)
    with budget_scope(b):
        with catalog_scope():
            for _ in range(3):
                await client.get_json("/ogc/layers")
        assert b.used == 0 and b.catalog_requests == 3
        await client.get_json("/ogc/layers")
    assert b.used == 1


async def test_get_retried_on_503_and_retries_count(client, router, sleeps):
    route = router.get(f"{ORIGIN}/ogc/layers").mock(side_effect=[
        httpx.Response(503, content=b""), httpx.Response(502, text="x"), httpx.Response(200, json={"ok": 1}),
    ])
    b = RequestBudget(limit=10)
    with budget_scope(b):
        assert await client.get_json("/ogc/layers") == {"ok": 1}
    assert route.call_count == 3
    assert b.used == 3  # retries count toward the budget
    assert len(sleeps) == 2 and 2.0 <= sleeps[0] < 2.6 and 5.0 <= sleeps[1] < 5.6


async def test_get_gives_up_after_two_retries(client, router):
    route = router.get(f"{ORIGIN}/ogc/layers").mock(return_value=httpx.Response(503, content=b""))
    with pytest.raises(EnviroDataError) as ei:
        await client.get_json("/ogc/layers")
    assert ei.value.code == "unavailable" and route.call_count == 3


async def test_no_retry_on_4xx_or_500(client, router):
    route = router.get(f"{ORIGIN}/ogc/attributes/syn_air_sites").mock(
        return_value=httpx.Response(500, text="<p>boom</p>", headers={"content-type": "text/html"}))
    with pytest.raises(EnviroDataError):
        await client.get_json("/ogc/attributes/syn_air_sites", {"limit": 1})
    assert route.call_count == 1
    route2 = router.get(f"{ORIGIN}/ogc/attributes/syn_airnow").mock(
        return_value=httpx.Response(404, json={"error": "nope"}))
    with pytest.raises(EnviroDataError):
        await client.get_json("/ogc/attributes/syn_airnow", {"limit": 1})
    assert route2.call_count == 1


async def test_timeout_retried_for_safe_post(client, router):
    route = router.post(f"{ORIGIN}/ogc/identify").mock(side_effect=[
        httpx.ReadTimeout("timed out"), httpx.Response(200, json={"results": {}}),
    ])
    assert await client.post_json("/ogc/identify", {"lon": 0}) == {"results": {}}
    assert route.call_count == 2


async def test_unsafe_requests_never_retried():
    async def failing():
        failing.calls += 1
        raise EnviroDataError("unavailable", "x", retryable=True)

    failing.calls = 0

    async def no_sleep(_):
        return None

    with pytest.raises(EnviroDataError):
        await with_retries(failing, safe=False, sleep=no_sleep)
    assert failing.calls == 1
    assert is_safe("GET", "/x") and is_safe("POST", "/ogc/identify") and is_safe("POST", "/ogc/geometry/{table}")
    assert not is_safe("POST", "/projects/api/saved-maps") and not is_safe("DELETE", "/x")


async def test_redirects_are_not_followed(client, router):
    route = router.get(f"{ORIGIN}/explore/").mock(
        return_value=httpx.Response(308, headers={"location": "http://envirodata-nm.unm.edu/explore/"}))
    with pytest.raises(EnviroDataError) as ei:
        await client.get_text("/explore/")
    assert ei.value.code == "unexpected_redirect"
    assert route.call_count == 1
    post = router.post(f"{ORIGIN}/ogc/identify").mock(
        return_value=httpx.Response(302, headers={"location": "/auth/login?next=/ogc/identify"}))
    with pytest.raises(EnviroDataError) as ei:
        await client.post_json("/ogc/identify", {})
    assert ei.value.code == "auth_required" and post.call_count == 1


async def test_user_agent_and_https(client, router):
    route = router.get(f"{ORIGIN}/ogc/layers").mock(return_value=httpx.Response(200, json={}))
    await client.get_json("/ogc/layers")
    req = route.calls[0].request
    assert req.headers["user-agent"] == USER_AGENT
    assert USER_AGENT.startswith("envirodata-mcp/") and "(per-user MCP proxy)" in USER_AGENT
    assert req.url.scheme == "https"
    assert "gzip" in req.headers["accept-encoding"]


async def test_disallowed_request_never_sent(client, router):
    route = router.get(f"{ORIGIN}/projects/search-users").mock(return_value=httpx.Response(200, json=[]))
    with pytest.raises(EnviroDataError) as ei:
        await client.get_json("/projects/search-users", {"q": "a"})
    assert ei.value.code == "forbidden_by_policy"
    assert route.call_count == 0


def test_http_rewrite_and_unsafe_url():
    assert safe_site_url("http://envirodata-nm.unm.edu/ogc/wms/x?REQUEST=GetMap", ORIGIN) == (
        ORIGIN + "/ogc/wms/x?REQUEST=GetMap")
    assert safe_site_url("https://envirodata-nm.unm.edu/explore/?map=x", ORIGIN) == ORIGIN + "/explore/?map=x"
    for bad in ["https://evil.example.invalid/x", "ftp://envirodata-nm.unm.edu/x",
                "https://user:pw@envirodata-nm.unm.edu/x", "https://envirodata-nm.unm.edu.evil.invalid/",
                "https://envirodata-nm.unm.edu:99999/explore/", "https://[::1/x"]:
        with pytest.raises(EnviroDataError) as ei:
            safe_site_url(bad, ORIGIN)
        assert ei.value.code == "unsafe_url", bad


@pytest.mark.parametrize("url", [
    "https://envirodata-nm.unm.edu/../../projects/search-users",
    "https://envirodata-nm.unm.edu//projects/search-users",
    "https://envirodata-nm.unm.edu/projects/search-users",
    "https://envirodata-nm.unm.edu/%2Fprojects/search-users",
    "https://envirodata-nm.unm.edu/not/on/the/allowlist",
    "https://envirodata-nm.unm.edu/ogc/wms/x?REQUEST=GetFeatureInfo",
])
def test_safe_site_url_runs_the_allowlist(url):
    with pytest.raises(EnviroDataError) as ei:
        safe_site_url(url, ORIGIN)
    assert ei.value.code in ("unsafe_url", "forbidden_by_policy")


def test_query_encoding_and_request_line():
    qs = encode_query({"aoi_coordinates": "[[1,2]]", "limit": 5, "skip": None})
    assert qs == "aoi_coordinates=%5B%5B1%2C2%5D%5D&limit=5"
    n = request_line_length("GET", "/ogc/attributes/t", {"limit": 5})
    assert n == len("GET /ogc/attributes/t?limit=5 HTTP/1.1")


async def test_encoded_query_sent_verbatim(client, router):
    route = router.get(f"{ORIGIN}/ogc/attributes/syn_air_sites").mock(return_value=httpx.Response(200, json={}))
    await client.get_json("/ogc/attributes/syn_air_sites", {"aoi_coordinates": "[[1.5,2],[3,4]]"})
    raw = route.calls[0].request.url.raw_path.decode()
    assert raw == "/ogc/attributes/syn_air_sites?aoi_coordinates=%5B%5B1.5%2C2%5D%2C%5B3%2C4%5D%5D"


async def test_cookies_not_kept(client, router):
    route = router.get(f"{ORIGIN}/ogc/layers").mock(side_effect=[
        httpx.Response(200, json={}, headers={"set-cookie": "session=abc; Path=/"}),
        httpx.Response(200, json={}),
    ])
    await client.get_json("/ogc/layers")
    await client.get_json("/ogc/layers")
    assert "cookie" not in route.calls[1].request.headers


# ---- response-body caps (design §10.1) ------------------------------------------------------------------
async def test_gzip_body_past_the_cap_is_refused_while_streaming(client, router, monkeypatch):
    import gzip

    from envirodata_mcp.client import http as H

    monkeypatch.setitem(H.BODY_CAPS, "/ogc/geometry/{table}", 10_000)
    bomb = gzip.compress(b'{"features":[' + b" " * 1_000_000 + b"]}")
    assert len(bomb) < 10_000  # small on the wire, large decoded
    route = router.post(f"{ORIGIN}/ogc/geometry/syn_air_sites").mock(return_value=httpx.Response(
        200, content=bomb, headers={"content-encoding": "gzip", "content-type": "application/json"}))
    with pytest.raises(EnviroDataError) as ei:
        await client.post_json("/ogc/geometry/syn_air_sites", {"ids": [1]})
    assert ei.value.code == "too_large" and ei.value.endpoint_template == "/ogc/geometry/{table}"
    assert route.call_count == 1  # not retried
    ok = gzip.compress(b'{"features":[]}')
    route.mock(return_value=httpx.Response(200, content=ok, headers={"content-encoding": "gzip",
                                                                      "content-type": "application/json"}))
    assert await client.post_json("/ogc/geometry/syn_air_sites", {"ids": [1]}) == {"features": []}


async def test_plain_body_past_the_default_cap(client, router, monkeypatch):
    from envirodata_mcp.client import http as H

    monkeypatch.setattr(H, "DEFAULT_BODY_CAP", 1_000)
    router.get(f"{ORIGIN}/ogc/layers").mock(return_value=httpx.Response(200, json={"x": "y" * 5_000}))
    with pytest.raises(EnviroDataError) as ei:
        await client.get_json("/ogc/layers")
    assert ei.value.code == "too_large"
    router.get(f"{ORIGIN}/ogc/layers").mock(return_value=httpx.Response(200, json={"x": "y"}))
    assert await client.get_json("/ogc/layers") == {"x": "y"}


async def test_error_status_still_normalized_after_streaming(client, router):
    router.get(f"{ORIGIN}/ogc/attributes/syn_air_sites").mock(
        return_value=httpx.Response(404, json={"error": "nope"}))
    with pytest.raises(EnviroDataError) as ei:
        await client.get_json("/ogc/attributes/syn_air_sites", {"limit": 1})
    assert ei.value.code == "not_found" and ei.value.http_status == 404
