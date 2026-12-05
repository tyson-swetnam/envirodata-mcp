"""Session manager (design §3.2, §11.4 "Session"): lazy login, expiry, probe, lockout, logout.

All credentials here are obviously fake; respx mocks every request.
"""

from __future__ import annotations

import asyncio
import json
import logging

import httpx
import pytest

from envirodata_mcp import PRODUCTION_ORIGIN
from envirodata_mcp.client.budget import RequestBudget, budget_scope
from envirodata_mcp.client.errors import EnviroDataError, normalize
from envirodata_mcp.client.http import EnviroDataClient
from envirodata_mcp.client.session import (
    ACCOUNT_TIERS,
    LOGIN_URL,
    WRITE_TIERS,
    SessionManager,
    build_login_request,
    write_permit,
)
from envirodata_mcp.client.throttle import NullThrottle
from envirodata_mcp.config import load_settings
from envirodata_mcp.logging_setup import configure_logging
from envirodata_mcp.server import build_server, build_state
from tests.conftest import ORIGIN, _no_sleep, mock_catalog_routes

FAKE_USER = "test-user"
FAKE_PASS = "not-a-real-password"
FAKE_EMAIL = "someone@example.invalid"
COOKIE_VALUE = "fake-session-cookie-value"
LOGIN = f"{ORIGIN}/auth/login"
LOGOUT = f"{ORIGIN}/auth/logout"
PROJECTS = f"{ORIGIN}/explore/api/user-projects"
REPORTS = f"{ORIGIN}/explore/api/reports"
SAVED_MAPS = f"{ORIGIN}/projects/api/saved-maps"
TO_LOGIN = {"location": "/auth/login?next=%2Fexplore%2Fapi%2Fuser-projects",
            "set-cookie": "session=anonymous-cookie; HttpOnly; Path=/"}


class FakeClock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


def login_ok(uid: int = 42, username: str = FAKE_USER) -> httpx.Response:
    return httpx.Response(
        200,
        json={"message": "Login successful", "status": "success",
              "user": {"id": uid, "username": username, "email": FAKE_EMAIL, "roles": ["user"]}},
        headers={"set-cookie": f"session={COOKIE_VALUE}; HttpOnly; Path=/"},
    )


@pytest.fixture
def auth_settings(env):
    return load_settings({**env, "ENVIRODATA_USERNAME": FAKE_USER, "ENVIRODATA_PASSWORD": FAKE_PASS})


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def session(auth_settings, router, clock):
    return SessionManager(auth_settings, throttle=NullThrottle(), sleep=_no_sleep, clock=clock)


def _cookie(route, i: int = -1) -> str:
    return route.calls[i].request.headers.get("cookie", "")


# ---- login ------------------------------------------------------------------------------------------
async def test_lazy_login_once_under_concurrency(session, router):
    login = router.post(LOGIN).mock(return_value=login_ok())
    projects = router.get(PROJECTS).mock(return_value=httpx.Response(200, json=[]))
    assert not session.logged_in and login.call_count == 0  # nothing happens before the first call
    results = await asyncio.gather(*(session.get_json("/explore/api/user-projects") for _ in range(4)))
    assert results == [[], [], [], []]
    assert login.call_count == 1 and projects.call_count == 4
    assert all(f"session={COOKIE_VALUE}" in _cookie(projects, i) for i in range(4))
    assert session.logged_in and session.user_id == 42 and session.roles == ["user"]


async def test_login_request_shape_and_kept_fields(session, router):
    login = router.post(LOGIN).mock(return_value=login_ok())
    await session.ensure_login()
    req = login.calls[0].request
    assert str(req.url) == LOGIN_URL == PRODUCTION_ORIGIN + "/auth/login"
    assert req.headers["content-type"] == "application/json"
    assert json.loads(req.content) == {"username": FAKE_USER, "password": FAKE_PASS}
    # Only user id and roles are kept; the username only as a salted hash; the email nowhere.
    state_repr = repr(vars(session)) + repr(vars(session.scrubber))
    for needle in (FAKE_USER, FAKE_EMAIL, FAKE_PASS, "Login successful"):
        assert needle not in state_repr, needle


@pytest.mark.parametrize("resp", [
    httpx.Response(401, json={"error": "Invalid username or password"}),
    httpx.Response(400, json={"error": "Invalid username or password"}),
    httpx.Response(403, json={"error": "Invalid username or password"}),
    httpx.Response(401, text="<html><p>Unauthorized</p></html>", headers={"content-type": "text/html"}),
    # A redirect back to the login page (how a form login refuses credentials; unobserved here).
    httpx.Response(302, headers={"location": "/auth/login"}),
    httpx.Response(200, json={"status": "error", "error": "Invalid username or password"}),
    httpx.Response(200, json={"status": "success"}),  # no user object
    httpx.Response(200, json={"status": "success", "user": {"username": FAKE_USER}}),  # no id
    httpx.Response(200, text="<!doctype html><html>login</html>", headers={"content-type": "text/html"}),
    httpx.Response(201, json={"status": "success", "user": {"id": 1, "roles": ["user"]}}),  # not 200
])
async def test_failed_login_shapes_are_auth_failed_without_detail(session, router, resp):
    router.post(LOGIN).mock(return_value=resp)
    with pytest.raises(EnviroDataError) as ei:
        await session.ensure_login()
    err = ei.value
    assert err.code == "auth_failed"
    text = json.dumps(err.to_dict())
    assert "Invalid" not in text and FAKE_USER not in text and FAKE_PASS not in text
    assert err.server_message is None
    assert not session.logged_in and session.failures == 1
    assert session.attempts_without_success == 1


async def test_set_cookie_is_not_proof_of_login(session, router):
    router.post(LOGIN).mock(return_value=httpx.Response(
        200, json={"status": "error"}, headers={"set-cookie": f"session={COOKIE_VALUE}; Path=/"}))
    with pytest.raises(EnviroDataError):
        await session.ensure_login()
    assert not session.logged_in
    assert len(session.client.http.cookies) == 0  # the jar is cleared after a failed login


@pytest.mark.parametrize("resp,code", [
    (httpx.Response(503), "unavailable"),
    (httpx.Response(500), "upstream_error"),
    (httpx.Response(429, json={"error": "Too many requests"}), "unavailable"),
    # A proxy or WAF page, a deploy-time 404/405: not an answer about the credentials.
    (httpx.Response(403, text="<html><p>Forbidden</p></html>", headers={"content-type": "text/html"}),
     "upstream_error"),
    (httpx.Response(404, text="<html><p>Not Found</p></html>", headers={"content-type": "text/html"}),
     "upstream_error"),
    (httpx.Response(405, json={"error": "Method not allowed"}), "upstream_error"),
])
async def test_login_server_errors_are_not_credential_failures(session, router, resp, code):
    router.post(LOGIN).mock(return_value=resp)
    with pytest.raises(EnviroDataError) as ei:
        await session.ensure_login()
    assert ei.value.code == code and session.failures == 0 and not session.disabled
    assert ei.value.server_message is None
    # ... but it is an attempt: it counts toward the 60 s spacing and the attempts cap.
    assert session.attempts_without_success == 1


async def test_login_timeout(session, router):
    router.post(LOGIN).mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(EnviroDataError) as ei:
        await session.ensure_login()
    assert ei.value.code == "timeout" and session.failures == 0
    assert session.attempts_without_success == 1


async def test_login_read_timeout_is_45s(session, auth_settings):
    req = build_login_request(session.client.http, auth_settings)
    assert req.extensions["timeout"]["read"] == 45.0


async def test_login_rate_limit_one_attempt_per_60s(session, router, clock):
    login = router.post(LOGIN).mock(side_effect=[httpx.Response(401, json={"error": "x"}), login_ok()])
    with pytest.raises(EnviroDataError):
        await session.ensure_login()
    clock.advance(30)
    with pytest.raises(EnviroDataError) as ei:
        await session.ensure_login()
    assert ei.value.code == "auth_failed" and ei.value.retryable
    assert ei.value.details["retry_after_s"] == 30
    assert login.call_count == 1  # the second call sent nothing
    clock.advance(31)
    await session.ensure_login()
    assert login.call_count == 2 and session.logged_in and session.failures == 0


async def test_three_failures_disable_account_tools(auth_settings, router, clock):
    state = build_state(auth_settings, throttle=NullThrottle(), sleep=_no_sleep, clock=clock)
    session = state.session
    login = router.post(LOGIN).mock(return_value=httpx.Response(401, json={"error": "bad"}))
    for _ in range(3):
        with pytest.raises(EnviroDataError) as ei:
            await session.ensure_login()
        assert ei.value.code == "auth_failed"
        clock.advance(61)
    assert session.disabled and login.call_count == 3
    clock.advance(3600)
    with pytest.raises(EnviroDataError) as ei:
        await session.get_json("/explore/api/user-projects")
    assert ei.value.code == "auth_failed" and "disabled" in ei.value.message
    with pytest.raises(EnviroDataError) as ei:
        state.require_session()
    assert ei.value.code == "auth_failed"
    assert login.call_count == 3  # never again in this process


# ---- origin and testing mode ------------------------------------------------------------------------
async def test_login_only_to_production_origin(auth_settings, env):
    # A client bound to another origin is refused even with production settings.
    other = httpx.AsyncClient(base_url="https://test.example.invalid")
    with pytest.raises(EnviroDataError) as ei:
        build_login_request(other, auth_settings)
    assert ei.value.code == "forbidden_by_policy"
    await other.aclose()
    # Testing mode: no credentials are loaded and no session exists at all.
    testing = load_settings({**env, "ENVIRODATA_TESTING": "1", "ENVIRODATA_BASE_URL": "https://test.example.invalid",
                             "ENVIRODATA_USERNAME": FAKE_USER, "ENVIRODATA_PASSWORD": FAKE_PASS})
    assert build_state(testing, throttle=NullThrottle()).session is None
    with pytest.raises(ValueError):
        SessionManager(testing, throttle=NullThrottle())
    prod_client = httpx.AsyncClient(base_url=PRODUCTION_ORIGIN)
    with pytest.raises(EnviroDataError):
        build_login_request(prod_client, testing)  # the configuration check refuses testing mode too
    await prod_client.aclose()


async def test_testing_mode_never_sends_credentials(env, router):
    base = "https://test.example.invalid"
    testing = load_settings({**env, "ENVIRODATA_TESTING": "1", "ENVIRODATA_BASE_URL": base,
                             "ENVIRODATA_USERNAME": FAKE_USER, "ENVIRODATA_PASSWORD": FAKE_PASS})
    test_login = router.post(f"{base}/auth/login").mock(return_value=login_ok())
    prod_login = router.post(LOGIN).mock(return_value=login_ok())
    server = build_server(testing, throttle=NullThrottle(), sleep=_no_sleep)
    from mcp import Client

    async with Client(server) as c:
        names = {t.name for t in (await c.list_tools()).tools}
        res = await c.call_tool("whoami", {"check": True})
    assert "whoami" in names and "list_projects" not in names
    out = res.structured_content
    assert out["configured"] is False and out["testing_mode"] is True and out["checked"] is False
    assert test_login.call_count == 0 and prod_login.call_count == 0


def test_account_tiers_never_include_writes(session):
    assert "writes" not in ACCOUNT_TIERS
    for method, path in [("POST", "/projects/api/saved-maps"), ("DELETE", "/projects/api/saved-maps/3"),
                         ("PATCH", "/projects/3/update"), ("POST", "/explore/api/reports/4/generate")]:
        with pytest.raises(EnviroDataError) as ei:
            session.client.check(method, path)
        assert ei.value.code == "forbidden_by_policy"
    session.client.check("GET", "/projects/7/detail")
    session.client.check("POST", "/auth/login")


def test_anonymous_client_cannot_reach_session_or_account_rows(settings):
    anon = EnviroDataClient(settings, throttle=NullThrottle())
    for method, path in [("POST", "/auth/login"), ("POST", "/auth/logout"), ("GET", "/explore/api/user-projects")]:
        with pytest.raises(EnviroDataError):
            anon.check(method, path)


# ---- expiry ------------------------------------------------------------------------------------------
async def test_302_on_read_relogs_in_once_and_retries(session, router, clock):
    login = router.post(LOGIN).mock(return_value=login_ok())
    projects = router.get(PROJECTS).mock(side_effect=[httpx.Response(302, headers=TO_LOGIN),
                                                      httpx.Response(200, json=[])])
    await session.ensure_login()
    clock.advance(3600)
    assert await session.get_json("/explore/api/user-projects") == []
    assert login.call_count == 2 and projects.call_count == 2
    assert f"session={COOKIE_VALUE}" in _cookie(projects, 1)


async def test_second_302_is_session_expired(session, router, clock):
    login = router.post(LOGIN).mock(return_value=login_ok())
    router.get(PROJECTS).mock(return_value=httpx.Response(302, headers=TO_LOGIN))
    await session.ensure_login()
    clock.advance(3600)
    with pytest.raises(EnviroDataError) as ei:
        await session.get_json("/explore/api/user-projects")
    assert ei.value.code == "session_expired"
    assert login.call_count == 2  # one re-login only
    assert not session.logged_in and len(session.client.http.cookies) == 0


async def test_relogin_within_60s_is_refused(session, router):
    login = router.post(LOGIN).mock(return_value=login_ok())
    router.get(PROJECTS).mock(return_value=httpx.Response(302, headers=TO_LOGIN))
    with pytest.raises(EnviroDataError) as ei:
        await session.get_json("/explore/api/user-projects")
    assert ei.value.code == "session_expired" and ei.value.retryable
    assert login.call_count == 1


async def test_json_403_probe_shows_loss_then_relogin_and_retry(session, router, clock):
    login = router.post(LOGIN).mock(return_value=login_ok())
    reports = router.get(REPORTS).mock(side_effect=[httpx.Response(403, json={"error": "Forbidden"}),
                                                    httpx.Response(200, json={"reports": []})])
    probe = router.get(PROJECTS).mock(return_value=httpx.Response(302, headers=TO_LOGIN))
    await session.ensure_login()
    clock.advance(3600)
    assert await session.get_json("/explore/api/reports") == {"reports": []}
    assert probe.call_count == 1 and login.call_count == 2 and reports.call_count == 2


@pytest.mark.parametrize("first", [
    httpx.Response(403, json={"error": "Forbidden"}),
    httpx.Response(401, json={"message": "no"}),
    httpx.Response(200, text="<!DOCTYPE html><html>login</html>", headers={"content-type": "text/html"}),
    httpx.Response(404, text="<html><p>Not Found</p></html>", headers={"content-type": "text/html"}),
])
async def test_probe_alive_means_original_error_stands(session, router, clock, first):
    login = router.post(LOGIN).mock(return_value=login_ok())
    reports = router.get(REPORTS).mock(return_value=first)
    probe = router.get(PROJECTS).mock(return_value=httpx.Response(200, json=[]))
    await session.ensure_login()
    clock.advance(3600)
    with pytest.raises(EnviroDataError) as ei:
        await session.get_json("/explore/api/reports")
    assert ei.value.code in ("forbidden", "upstream_error", "not_found")
    assert probe.call_count == 1 and login.call_count == 1 and reports.call_count == 1
    assert session.logged_in


async def test_json_404_does_not_probe(session, router):
    router.post(LOGIN).mock(return_value=login_ok())
    router.get(f"{ORIGIN}/projects/9/detail").mock(return_value=httpx.Response(
        404, json={"error": "Project not found"}))
    probe = router.get(PROJECTS).mock(return_value=httpx.Response(200, json=[]))
    with pytest.raises(EnviroDataError) as ei:
        await session.get_json("/projects/9/detail")
    assert ei.value.code == "not_found" and probe.call_count == 0


async def test_html_where_json_expected_probe_loss_relogs_in(session, router, clock):
    login = router.post(LOGIN).mock(return_value=login_ok())
    router.get(SAVED_MAPS).mock(side_effect=[
        httpx.Response(200, text="<!DOCTYPE html><html>login</html>", headers={"content-type": "text/html"}),
        httpx.Response(200, json=[])])
    router.get(PROJECTS).mock(return_value=httpx.Response(302, headers=TO_LOGIN))
    await session.ensure_login()
    clock.advance(3600)
    assert await session.get_json("/projects/api/saved-maps") == []
    assert login.call_count == 2


async def test_non_read_after_probe_loss_is_not_repeated(session, router, clock):
    # Widen the tiers on this test's client only (M3 enables them with the flag): a write that gets a
    # 403 runs the probe, and after a probe-confirmed loss it is not repeated (design §3.2).
    session.client.enabled_tiers = WRITE_TIERS
    login = router.post(LOGIN).mock(return_value=login_ok())
    write = router.post(SAVED_MAPS).mock(return_value=httpx.Response(403, json={"error": "Forbidden"}))
    router.get(PROJECTS).mock(return_value=httpx.Response(302, headers=TO_LOGIN))
    await session.ensure_login()
    clock.advance(3600)
    with pytest.raises(EnviroDataError) as ei, write_permit():
        await session.send_write("POST", "/projects/api/saved-maps", json_body={"name": "synthetic"})
    assert ei.value.code == "session_expired"
    assert write.call_count == 1 and login.call_count == 1  # cleared; the next call logs in lazily
    assert not session.logged_in


async def test_non_read_with_its_own_302_is_retried_once(session, router, clock):
    session.client.enabled_tiers = WRITE_TIERS
    router.post(LOGIN).mock(return_value=login_ok())
    write = router.post(SAVED_MAPS).mock(side_effect=[httpx.Response(302, headers=TO_LOGIN),
                                                      httpx.Response(200, json={"id": 1})])
    await session.ensure_login()
    clock.advance(3600)
    with write_permit():
        resp = await session.send_write("POST", "/projects/api/saved-maps", json_body={})
    assert resp.status == 200 and resp.body == {"id": 1}
    assert write.call_count == 2


async def test_request_refuses_every_non_get(session, router):
    session.client.enabled_tiers = WRITE_TIERS
    for method in ("POST", "DELETE", "PATCH"):
        with pytest.raises(EnviroDataError) as ei:
            await session.request(method, "/projects/api/saved-maps")
        assert ei.value.code == "forbidden_by_policy"


def test_m2_session_never_sends_writes(session):
    with pytest.raises(EnviroDataError) as ei:
        session.client.check("POST", "/projects/api/saved-maps")
    assert ei.value.code == "forbidden_by_policy"


async def test_login_and_probe_count_against_the_call_budget(session, router, clock):
    router.post(LOGIN).mock(return_value=login_ok())
    router.get(REPORTS).mock(side_effect=[httpx.Response(403, json={"error": "Forbidden"}),
                                          httpx.Response(200, json={"reports": []})])
    router.get(PROJECTS).mock(return_value=httpx.Response(302, headers=TO_LOGIN))
    b = RequestBudget(limit=60)
    with budget_scope(b):
        await session.ensure_login()
        clock.advance(3600)
        await session.get_json("/explore/api/reports")
    # login, reports (403), probe (302), re-login, reports (200)
    assert b.used == 5


# ---- streamed GETs (project file downloads) ----------------------------------------------------------
async def test_stream_get_relogs_in_on_302_and_html(session, router, clock):
    login = router.post(LOGIN).mock(return_value=login_ok())
    path = f"{ORIGIN}/projects/7/detail"
    pdf = httpx.Response(200, content=b"%PDF-1.4 synthetic", headers={"content-type": "application/pdf"})
    router.get(path).mock(side_effect=[
        httpx.Response(302, headers=TO_LOGIN), pdf,
        httpx.Response(200, text="<!DOCTYPE html><html>login</html>", headers={"content-type": "text/html"}),
        httpx.Response(200, content=b"%PDF-1.4 synthetic", headers={"content-type": "application/pdf"}),
    ])
    router.get(PROJECTS).mock(return_value=httpx.Response(302, headers=TO_LOGIN))
    await session.ensure_login()
    clock.advance(3600)
    async with session.stream_get("/projects/7/detail") as resp:
        assert await resp.read_chunk() == b"%PDF-1.4 synthetic"
    clock.advance(3600)
    async with session.stream_get("/projects/7/detail") as resp:
        assert resp.content_type == "application/pdf"
    assert login.call_count == 3


async def test_stream_get_second_302_is_session_expired(session, router, clock):
    router.post(LOGIN).mock(return_value=login_ok())
    router.get(f"{ORIGIN}/projects/7/detail").mock(return_value=httpx.Response(302, headers=TO_LOGIN))
    await session.ensure_login()
    clock.advance(3600)
    with pytest.raises(EnviroDataError) as ei:
        async with session.stream_get("/projects/7/detail"):
            pass
    assert ei.value.code == "session_expired"


# ---- identity separation -----------------------------------------------------------------------------
async def test_anonymous_jar_never_carries_the_session_cookie(auth_settings, router, clock):
    mock_catalog_routes(router)
    state = build_state(auth_settings, throttle=NullThrottle(), sleep=_no_sleep, clock=clock)
    router.post(LOGIN).mock(return_value=login_ok())
    projects = router.get(PROJECTS).mock(return_value=httpx.Response(200, json=[]))
    layers = router.get(f"{ORIGIN}/ogc/layers").mock(return_value=httpx.Response(
        200, json={"layers": []}, headers={"set-cookie": "session=anon-set-cookie; Path=/"}))
    assert state.session is not None and state.session.client is not state.client
    await state.session.get_json("/explore/api/user-projects")
    await state.client.get_json("/ogc/layers")
    await state.client.get_json("/ogc/layers")
    assert all("cookie" not in c.request.headers for c in layers.calls)
    assert f"session={COOKIE_VALUE}" in _cookie(projects)
    # The anonymous response's cookie did not reach the session jar either.
    await state.session.get_json("/explore/api/user-projects")
    assert "anon-set-cookie" not in _cookie(projects)
    # The two clients share one throttle.
    assert state.session.client.throttle is state.client.throttle


async def test_public_tools_send_no_cookie_after_login(auth_settings, router, clock):
    from mcp import Client

    from tests.conftest import attr_payload, row

    state = build_state(auth_settings, throttle=NullThrottle(), sleep=_no_sleep, clock=clock)
    mock_catalog_routes(router)
    router.post(LOGIN).mock(return_value=login_ok())
    router.get(PROJECTS).mock(return_value=httpx.Response(200, json=[]))
    attrs = router.get(f"{ORIGIN}/ogc/attributes/syn_air_sites").mock(return_value=httpx.Response(
        200, json=attr_payload([row(1)], total=1)))
    server = build_server(auth_settings, state=state)
    async with Client(server) as c:
        res = await c.call_tool("whoami", {"check": True})
        assert res.structured_content["logged_in"] is True
        res = await c.call_tool("query_features", {"layer": 17, "limit": 1})
        assert not res.is_error
    assert attrs.call_count >= 1
    account_paths = {"/auth/login", "/auth/logout", "/explore/api/user-projects"}
    public_calls = [c for c in router.calls if c.request.url.path not in account_paths]
    assert len(public_calls) >= 6  # catalog build + the attributes query
    for call in public_calls:
        assert "cookie" not in call.request.headers, call.request.url.path


# ---- logout ------------------------------------------------------------------------------------------
async def test_logout_on_shutdown(auth_settings, router):
    from mcp import Client

    mock_catalog_routes(router)
    router.post(LOGIN).mock(return_value=login_ok())
    router.get(PROJECTS).mock(return_value=httpx.Response(200, json=[]))
    logout = router.post(LOGOUT).mock(return_value=httpx.Response(
        200, json={"message": "Logout successful", "status": "success"}))
    server = build_server(auth_settings, throttle=NullThrottle(), sleep=_no_sleep)
    session = server.app_state.session
    async with Client(server) as c:
        res = await c.call_tool("whoami", {"check": True})
        assert res.structured_content["logged_in"] is True
        assert logout.call_count == 0
    assert logout.call_count == 1
    req = logout.calls[0].request
    assert req.headers["content-type"] == "application/json" and req.content == b""
    assert f"session={COOKIE_VALUE}" in req.headers.get("cookie", "")
    assert not session.logged_in and len(session.client.http.cookies) == 0


async def test_logout_failures_are_ignored(session, router):
    router.post(LOGIN).mock(return_value=login_ok())
    router.post(LOGOUT).mock(side_effect=httpx.ConnectError("down"))
    await session.ensure_login()
    await session.aclose()  # no exception
    assert not session.logged_in and len(session.client.http.cookies) == 0


async def test_no_logout_when_never_logged_in(session, router):
    logout = router.post(LOGOUT).mock(return_value=httpx.Response(200, json={}))
    await session.aclose()
    assert logout.call_count == 0


# ---- normalizer: possible session loss on JSON 401/403 without an error key -------------------------
def test_json_401_without_error_key_flags_possible_session_loss():
    resp = httpx.Response(401, json={"message": "no"})
    with pytest.raises(EnviroDataError) as ei:
        normalize(resp, expect="json", endpoint_template="/explore/api/reports", authenticated_route=True,
                  has_session=True)
    assert ei.value.code == "forbidden" and ei.value.details.get("possible_session_loss")
    with pytest.raises(EnviroDataError) as ei:
        normalize(resp, expect="json", endpoint_template="/ogc/layers")
    assert not ei.value.details


# ---- logging -----------------------------------------------------------------------------------------
async def test_logs_never_contain_credentials_cookie_or_email(auth_settings, router, caplog):
    configure_logging("DEBUG")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    root.addHandler(caplog.handler)
    caplog.handler.setLevel(logging.DEBUG)
    try:
        clock = FakeClock()
        session = SessionManager(auth_settings, throttle=NullThrottle(), sleep=_no_sleep, clock=clock)
        router.post(LOGIN).mock(side_effect=[
            httpx.Response(401, json={"error": f"bad password for {FAKE_USER} <{FAKE_EMAIL}>"}), login_ok(),
            login_ok()])
        router.get(PROJECTS).mock(side_effect=[
            httpx.Response(302, headers=TO_LOGIN),
            httpx.Response(200, json=[{"id": 1, "owner": FAKE_USER, "email": FAKE_EMAIL}])])
        router.post(LOGOUT).mock(return_value=httpx.Response(200, json={"status": "success"}))
        with pytest.raises(EnviroDataError):
            await session.ensure_login()
        clock.advance(61)
        await session.ensure_login()
        clock.advance(61)
        out = await session.get_json("/explore/api/user-projects")
        assert out == [{"id": 1, "owner": "you"}]
        await session.aclose()
    finally:
        root.removeHandler(caplog.handler)
    text = caplog.text
    assert "/auth/login" in text and "/explore/api/user-projects" in text
    for needle in (FAKE_USER, FAKE_PASS, FAKE_EMAIL, COOKIE_VALUE, "anonymous-cookie", "session=", "Cookie"):
        assert needle not in text, needle


# ---- login failure accounting (review fixes) ----------------------------------------------------------
async def test_redirects_on_login_count_as_credential_failures(session, router, clock):
    # A redirect back to the login page is how a form login refuses credentials: it must reach the
    # 3-failure lockout, not retry the real account forever.
    login = router.post(LOGIN).mock(return_value=httpx.Response(302, headers={"location": "/auth/login"}))
    for _ in range(3):
        with pytest.raises(EnviroDataError) as ei:
            await session.ensure_login()
        assert ei.value.code == "auth_failed"
        clock.advance(61)
    assert session.disabled and login.call_count == 3


async def test_any_kind_of_failed_attempt_reaches_the_attempts_cap(session, router, clock):
    html403 = httpx.Response(403, text="<html><p>Forbidden</p></html>", headers={"content-type": "text/html"})
    login = router.post(LOGIN).mock(side_effect=[
        httpx.Response(503), httpx.ReadTimeout("slow"), httpx.Response(429), html403, httpx.ConnectError("down"),
        login_ok()])
    codes = []
    for _ in range(5):
        with pytest.raises(EnviroDataError) as ei:
            await session.ensure_login()
        codes.append(ei.value.code)
        clock.advance(61)
    assert codes[:4] == ["unavailable", "timeout", "unavailable", "upstream_error"]
    # No credential failure was ever seen: the cap is reported as unavailable (not retryable), so
    # the user is not told to check credentials that may be fine (design §3.2).
    assert codes[4] == "unavailable" and "in a row" in session.disabled_error().message
    assert session.disabled_error().retryable is False
    assert session.disabled and session.failures == 0 and login.call_count == 5
    clock.advance(3600)
    with pytest.raises(EnviroDataError) as ei:
        await session.get_json("/explore/api/user-projects")
    assert ei.value.code == "unavailable" and not ei.value.retryable
    assert login.call_count == 5  # never again in this process


async def test_attempts_cap_after_a_credential_failure_is_auth_failed(session, router, clock):
    bad = httpx.Response(401, json={"status": "error"})
    login = router.post(LOGIN).mock(side_effect=[
        bad, httpx.Response(503), httpx.Response(503), bad, httpx.Response(503), login_ok()])
    codes = []
    for _ in range(5):
        with pytest.raises(EnviroDataError) as ei:
            await session.ensure_login()
        codes.append(ei.value.code)
        clock.advance(61)
    assert codes == ["auth_failed", "unavailable", "unavailable", "auth_failed", "auth_failed"]
    assert session.disabled and session.failures == 2 and login.call_count == 5
    assert session.disabled_error().code == "auth_failed" and "in a row" in session.disabled_error().message


async def test_a_success_resets_the_attempts_cap(session, router, clock):
    router.post(LOGIN).mock(side_effect=[httpx.Response(503)] * 4 + [login_ok()])
    for _ in range(4):
        with pytest.raises(EnviroDataError):
            await session.ensure_login()
        clock.advance(61)
    await session.ensure_login()
    assert session.logged_in and session.attempts_without_success == 0 and not session.disabled


@pytest.mark.parametrize("failure", [httpx.Response(503), httpx.ReadTimeout("slow"), httpx.ConnectError("down"),
                                     httpx.Response(429)])
async def test_spacing_after_a_site_failure_is_not_auth_failed(session, router, clock, failure):
    login = router.post(LOGIN).mock(side_effect=[failure, login_ok()])
    with pytest.raises(EnviroDataError):
        await session.ensure_login()
    clock.advance(20)
    with pytest.raises(EnviroDataError) as ei:
        await session.ensure_login()
    err = ei.value
    # Nothing was wrong with the credentials: no "check the configured credentials" hint.
    assert err.code == "unavailable" and err.retryable and err.details["retry_after_s"] == 40
    assert "credentials" not in err.hint
    assert login.call_count == 1
    clock.advance(41)
    await session.ensure_login()
    assert session.logged_in


async def test_cancelled_login_is_spaced_but_not_auth_failed(session, router, clock):
    entered = asyncio.Event()
    sent = []

    async def hang(request):
        sent.append(request)
        entered.set()
        await asyncio.Event().wait()

    router.post(LOGIN).mock(side_effect=hang)
    task = asyncio.create_task(session.ensure_login())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    clock.advance(10)
    with pytest.raises(EnviroDataError) as ei:
        await session.ensure_login()
    assert ei.value.code == "unavailable" and len(sent) == 1
    assert session.attempts_without_success == 1 and session.failures == 0


async def test_budget_refusal_before_sending_is_not_an_attempt(session, router):
    login = router.post(LOGIN).mock(return_value=login_ok())
    with budget_scope(RequestBudget(limit=0)), pytest.raises(EnviroDataError):
        await session.ensure_login()
    assert login.call_count == 0 and session.attempts_without_success == 0
    await session.ensure_login()  # not refused by the 60 s spacing: nothing was sent
    assert login.call_count == 1 and session.logged_in


# ---- cookies: only the login response sets the session cookie -----------------------------------------
def _cookie_logins(router):
    """A login that sets session=cookie-<n> on its n-th call."""
    n = {"i": 0}

    def handler(request):
        n["i"] += 1
        return httpx.Response(200, json={"status": "success", "user": {"id": 42, "roles": ["user"]}},
                              headers={"set-cookie": f"session=cookie-{n['i']}; HttpOnly; Path=/"})

    return router.post(LOGIN).mock(side_effect=handler)


async def test_late_302_does_not_overwrite_a_fresh_login_cookie(session, router, clock):
    login = _cookie_logins(router)
    b_sent = asyncio.Event()
    relogged = asyncio.Event()

    async def projects(request):  # task A
        if "session=cookie-2" in request.headers.get("cookie", ""):
            relogged.set()
            return httpx.Response(200, json=[])
        await b_sent.wait()  # both requests went out with the expired cookie
        return httpx.Response(302, headers=TO_LOGIN)

    async def maps(request):  # task B
        if "session=cookie-2" in request.headers.get("cookie", ""):
            return httpx.Response(200, json=[])
        b_sent.set()
        await relogged.wait()  # this 302 (with its anonymous Set-Cookie) arrives after A's re-login
        return httpx.Response(302, headers=TO_LOGIN)

    router.get(PROJECTS).mock(side_effect=projects)
    saved = router.get(SAVED_MAPS).mock(side_effect=maps)
    await session.ensure_login()
    clock.advance(3600)
    a, b = await asyncio.gather(session.get_json("/explore/api/user-projects"),
                                session.get_json("/projects/api/saved-maps"))
    assert a == [] and b == []
    assert login.call_count == 2
    assert "session=cookie-2" in _cookie(saved)
    # The session stays usable: no 60 s outage after the race.
    assert await session.get_json("/projects/api/saved-maps") == [] and login.call_count == 2
    assert "anonymous-cookie" not in _cookie(saved)


async def test_stale_probe_302_does_not_clear_a_newer_session(session, router, clock):
    login = _cookie_logins(router)
    relogged = asyncio.Event()

    def fresh(request):
        return "session=cookie-2" in request.headers.get("cookie", "")

    def reports(request):
        return httpx.Response(200, json={"reports": []}) if fresh(request) else \
            httpx.Response(403, json={"error": "Forbidden"})

    async def probe(request):
        if fresh(request):
            return httpx.Response(200, json=[])
        await relogged.wait()  # the probe's 302 is handled after another task's re-login
        return httpx.Response(302, headers=TO_LOGIN)

    def maps(request):
        if fresh(request):
            relogged.set()
            return httpx.Response(200, json=[])
        return httpx.Response(302, headers=TO_LOGIN)

    router.get(REPORTS).mock(side_effect=reports)
    router.get(PROJECTS).mock(side_effect=probe)
    router.get(SAVED_MAPS).mock(side_effect=maps)
    await session.ensure_login()
    clock.advance(3600)
    a, b = await asyncio.gather(session.get_json("/explore/api/reports"),
                                session.get_json("/projects/api/saved-maps"))
    assert a == {"reports": []} and b == []
    assert login.call_count == 2 and session.logged_in and len(session.client.http.cookies) == 1


async def test_invalidate_ignores_an_older_generation(session, router):
    _cookie_logins(router)
    await session.ensure_login()
    await session._invalidate(session._generation - 1)
    assert session.logged_in and len(session.client.http.cookies) == 1
    await session._invalidate(session._generation)
    assert not session.logged_in and len(session.client.http.cookies) == 0


async def test_concurrent_302s_relogin_exactly_once(session, router, clock):
    login = _cookie_logins(router)
    stale: list[httpx.Request] = []
    all_stale = asyncio.Event()

    async def handler(request):
        if "session=cookie-2" in request.headers.get("cookie", ""):
            return httpx.Response(200, json=[])
        stale.append(request)
        if len(stale) == 4:
            all_stale.set()
        await all_stale.wait()  # all four requests went out with the expired cookie
        return httpx.Response(302, headers=TO_LOGIN)

    projects = router.get(PROJECTS).mock(side_effect=handler)
    await session.ensure_login()
    clock.advance(3600)
    results = await asyncio.gather(*(session.get_json("/explore/api/user-projects") for _ in range(4)))
    assert results == [[], [], [], []]
    assert login.call_count == 2  # the first login and exactly one re-login
    assert projects.call_count == 8


async def test_session_cookie_refresh_on_2xx_is_kept(session, router):
    router.post(LOGIN).mock(return_value=login_ok())
    projects = router.get(PROJECTS).mock(side_effect=[
        httpx.Response(200, json=[], headers={"set-cookie": "session=refreshed-cookie; HttpOnly; Path=/"}),
        httpx.Response(200, json=[])])
    await session.get_json("/explore/api/user-projects")
    await session.get_json("/explore/api/user-projects")
    assert "session=refreshed-cookie" in _cookie(projects, 1)


# ---- send_once guards ---------------------------------------------------------------------------------
async def test_send_once_refuses_template_mismatch_and_other_origins(session, router):
    login = router.post(LOGIN).mock(return_value=login_ok())
    logout = router.post(LOGOUT).mock(return_value=httpx.Response(200, json={}))
    other = router.post("https://other.example.invalid/auth/login").mock(return_value=login_ok())
    req = session.client.http.build_request("POST", LOGOUT, content=b"")
    with pytest.raises(EnviroDataError) as ei:
        await session.client.send_once(req, template="/auth/login")
    assert ei.value.code == "forbidden_by_policy"
    req = httpx.Request("POST", "https://other.example.invalid/auth/login", json={"username": "x"})
    with pytest.raises(EnviroDataError) as ei:
        await session.client.send_once(req, template="/auth/login")
    assert ei.value.code == "forbidden_by_policy"
    assert login.call_count == logout.call_count == other.call_count == 0


# ---- errors leaving the session manager ---------------------------------------------------------------
@pytest.mark.parametrize("first", [
    httpx.Response(403, json={"error": f"Forbidden: owned by {FAKE_EMAIL}"}),
    httpx.Response(404, text=f"<html><p>Not Found for {FAKE_EMAIL}</p></html>", headers={"content-type": "text/html"}),
])
async def test_session_errors_drop_internal_flag_and_redact_emails(session, router, clock, first):
    router.post(LOGIN).mock(return_value=login_ok())
    router.get(REPORTS).mock(return_value=first)
    router.get(PROJECTS).mock(return_value=httpx.Response(200, json=[]))
    await session.ensure_login()
    with pytest.raises(EnviroDataError) as ei:
        await session.get_json("/explore/api/reports")
    text = json.dumps(ei.value.to_dict())
    assert "possible_session_loss" not in text
    assert FAKE_EMAIL not in text and "example.invalid" not in text
    assert ei.value.server_message  # the message itself is kept, redacted


async def test_stream_errors_drop_internal_flag(session, router):
    router.post(LOGIN).mock(return_value=login_ok())
    router.get(f"{ORIGIN}/projects/7/detail").mock(return_value=httpx.Response(
        403, json={"error": f"Forbidden for {FAKE_EMAIL}"}))
    router.get(PROJECTS).mock(return_value=httpx.Response(200, json=[]))
    with pytest.raises(EnviroDataError) as ei:
        async with session.stream_get("/projects/7/detail"):
            pass
    text = json.dumps(ei.value.to_dict())
    assert "possible_session_loss" not in text and FAKE_EMAIL not in text


# ---- one connection pool for both clients (design §3.1) ------------------------------------------------
async def test_session_client_shares_the_connection_pool(auth_settings, router):
    from envirodata_mcp.client.http import POOL_LIMITS, SharedTransport

    mock_catalog_routes(router)
    router.post(LOGIN).mock(return_value=login_ok())
    router.post(LOGOUT).mock(return_value=httpx.Response(200, json={}))
    router.get(PROJECTS).mock(return_value=httpx.Response(200, json=[]))
    state = build_state(auth_settings, throttle=NullThrottle(), sleep=_no_sleep)
    shared = state.session.client.transport
    assert isinstance(shared, SharedTransport) and shared._inner is state.client.transport
    assert POOL_LIMITS.max_connections == 2
    assert state.client.transport._pool._max_connections == 2
    await state.session.get_json("/explore/api/user-projects")
    await state.session.aclose()  # closing the session client leaves the shared pool open
    assert await state.client.get_json("/ogc/layers")
    await state.client.aclose()
