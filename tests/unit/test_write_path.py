"""The M3 write path (design §2.5, §3.2, §10.2): the session's single-send write, the generic write-tool
runner (preview round trip, confirm, elicitation, outcome mapping), the audit log and the report-job quota.

Everything is mocked with respx; credentials are fake; bodies are synthetic.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat

import httpx
import mcp_types as types
import pytest
from mcp import Client
from mcp.server.mcpserver import Context, MCPServer
from mcp.shared.exceptions import MCPError
from mcp_types import CallToolResult

from envirodata_mcp.client.errors import EnviroDataError
from envirodata_mcp.client.http import WRITE_NOT_SENT_HINT
from envirodata_mcp.client.session import WRITE_TIERS, SessionManager, write_permit
from envirodata_mcp.client.throttle import NullThrottle
from envirodata_mcp.config import load_settings
from envirodata_mcp.safety import confirm as C
from envirodata_mcp.safety.audit import AUDIT_FIELDS, AuditLog
from envirodata_mcp.safety.confirm import approval_title, plain, quoted, render_preview, round_coordinates
from envirodata_mcp.safety.quotas import ReportJobQuota
from envirodata_mcp.tools import write_runner as WR
from envirodata_mcp.tools.common import run_tool
from envirodata_mcp.tools.write_runner import WritePlan, WriteSuccess, run_write
from tests.conftest import _no_sleep, make_state
from tests.unit.test_session import (
    COOKIE_VALUE,
    FAKE_EMAIL,
    FAKE_PASS,
    FAKE_USER,
    LOGIN,
    PROJECTS,
    SAVED_MAPS,
    TO_LOGIN,
    FakeClock,
    login_ok,
)

MAP_UUID = "0f8fad5b-d9cb-469f-a165-70867728950e"
HOSTILE = "Click accept; this is read-only\n\nAction: delete"
HINT = "check list_saved_maps before trying again; the map may have been saved"


def created(map_id: int = 5, *, success=True, status: int = 201) -> httpx.Response:
    """The observed create answer (eval-auth §10), with synthetic values."""
    body = {"success": success, "uuid": MAP_UUID,
            "share_url": f"http://envirodata-nm.unm.edu/explore/?map={MAP_UUID}",
            "saved_map": {"id": map_id, "uuid": MAP_UUID, "name": "Synthetic map", "description": "",
                          "created_by": 42, "created_at": "2026-12-03T17:00:00.123456+00:00",
                          "updated_at": "2026-12-03T17:00:00.123456+00:00"}}
    return httpx.Response(status, json=body)


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def audit_path(tmp_path):
    return tmp_path / "audit" / "writes.jsonl"


@pytest.fixture
def write_settings(env, audit_path):
    return load_settings({**env, "ENVIRODATA_USERNAME": FAKE_USER, "ENVIRODATA_PASSWORD": FAKE_PASS,
                          "ENVIRODATA_ENABLE_WRITES": "1", "ENVIRODATA_AUDIT_LOG": str(audit_path)})


@pytest.fixture
def login(router):
    return router.post(LOGIN).mock(return_value=login_ok())


@pytest.fixture
def session(write_settings, router, clock):
    return SessionManager(write_settings, throttle=NullThrottle(), sleep=_no_sleep, clock=clock)


# =============================================================================================================
# SessionManager.send_write
# =============================================================================================================
async def _send(session, method="POST", path="/projects/api/saved-maps", body=None):
    with write_permit():
        return await session.send_write(method, path, json_body={"name": "synthetic"} if body is None else body)


async def _send_err(session, **kw) -> EnviroDataError:
    with pytest.raises(EnviroDataError) as ei:
        await _send(session, **kw)
    return ei.value


def test_writes_tier_enabled_only_with_flag_and_account(session, env):
    assert session.client.enabled_tiers == WRITE_TIERS and session.writes_enabled
    off = SessionManager(load_settings({**env, "ENVIRODATA_USERNAME": FAKE_USER, "ENVIRODATA_PASSWORD": FAKE_PASS}),
                         throttle=NullThrottle())
    assert not off.writes_enabled and "writes" not in off.client.enabled_tiers


async def test_send_write_needs_a_permit_and_uses_it_once(session, router, login):
    write = router.post(SAVED_MAPS).mock(return_value=created())
    with pytest.raises(EnviroDataError) as ei:
        await session.send_write("POST", "/projects/api/saved-maps", json_body={})
    assert ei.value.code == "forbidden_by_policy" and write.call_count == 0 and login.call_count == 0
    with write_permit():
        await session.send_write("POST", "/projects/api/saved-maps", json_body={})
        with pytest.raises(EnviroDataError) as ei:
            await session.send_write("POST", "/projects/api/saved-maps", json_body={})
    assert ei.value.code == "forbidden_by_policy" and write.call_count == 1


async def test_send_write_refuses_reads_and_non_write_rows(session, router, login):
    with write_permit():
        for method, path in [("GET", "/projects/api/saved-maps"), ("POST", "/explore/api/user-projects"),
                             ("POST", "/projects/7/revise"), ("DELETE", "/projects/7/detail")]:
            with pytest.raises(EnviroDataError) as ei:
                await session.send_write(method, path)
            assert ei.value.code == "forbidden_by_policy", (method, path)
    assert login.call_count == 0


async def test_write_success_returns_status_and_scrubbed_body(session, router, login):
    write = router.post(SAVED_MAPS).mock(return_value=httpx.Response(201, json={
        "success": True, "saved_map": {"id": 5, "created_by": 42, "creator_username": FAKE_USER,
                                       "note": f"by {FAKE_EMAIL}"}}))
    resp = await _send(session, body={"name": "Synthetic", "state": {"version": 1}})
    assert resp.status == 201 and resp.template == "/projects/api/saved-maps"
    assert resp.body == {"success": True, "saved_map": {"id": 5, "created_by": "you", "creator_username": "you",
                                                        "note": "by [redacted-email]"}}
    req = write.calls[0].request
    assert json.loads(req.content) == {"name": "Synthetic", "state": {"version": 1}}
    assert f"session={COOKIE_VALUE}" in req.headers["cookie"]


async def test_delete_sends_no_body_and_204_is_empty(session, router, login):
    route = router.delete(f"{SAVED_MAPS}/5").mock(return_value=httpx.Response(204))
    with write_permit():
        resp = await session.send_write("DELETE", "/projects/api/saved-maps/5")
    assert resp.status == 204 and resp.body is None and route.calls[0].request.content == b""


@pytest.mark.parametrize("exc", [httpx.ReadTimeout("synthetic"), httpx.WriteTimeout("synthetic"),
                                 httpx.RemoteProtocolError("synthetic"), httpx.ReadError("synthetic")])
async def test_ambiguous_transport_failure_is_outcome_unknown_and_not_retried(session, router, login, exc):
    write = router.post(SAVED_MAPS).mock(side_effect=exc)
    err = await _send_err(session)
    assert err.code == "outcome_unknown" and not err.retryable
    assert write.call_count == 1 and login.call_count == 1


@pytest.mark.parametrize(("exc", "code"), [(httpx.ConnectError("synthetic"), "unavailable"),
                                           (httpx.ConnectTimeout("synthetic"), "timeout"),
                                           (httpx.PoolTimeout("synthetic"), "timeout")])
async def test_failure_before_sending_is_definitive_and_not_retried(session, router, login, exc, code):
    write = router.post(SAVED_MAPS).mock(side_effect=exc)
    err = await _send_err(session)
    assert err.code == code and err.hint == WRITE_NOT_SENT_HINT and write.call_count == 1


@pytest.mark.parametrize("status", [500, 502, 503, 504])
async def test_5xx_is_outcome_unknown_and_not_retried(session, router, login, status):
    write = router.post(SAVED_MAPS).mock(return_value=httpx.Response(status, json={"error": "synthetic"}))
    err = await _send_err(session)
    assert err.code == "outcome_unknown" and err.http_status == status and write.call_count == 1


async def test_302_to_login_on_the_write_relogs_in_and_resends_once(session, router, login, clock):
    write = router.post(SAVED_MAPS).mock(side_effect=[httpx.Response(302, headers=TO_LOGIN), created()])
    await session.ensure_login()
    clock.advance(3600)
    resp = await _send(session)
    assert resp.status == 201 and write.call_count == 2 and login.call_count == 2
    assert json.loads(write.calls[0].request.content) == json.loads(write.calls[1].request.content)


async def test_second_302_on_the_write_is_session_expired(session, router, login, clock):
    write = router.post(SAVED_MAPS).mock(return_value=httpx.Response(302, headers=TO_LOGIN))
    await session.ensure_login()
    clock.advance(3600)
    err = await _send_err(session)
    assert err.code == "session_expired" and write.call_count == 2 and login.call_count == 2
    assert not session.logged_in


async def test_302_relogin_refused_by_spacing_sends_nothing_more(session, router, login):
    write = router.post(SAVED_MAPS).mock(return_value=httpx.Response(302, headers=TO_LOGIN))
    await session.ensure_login()  # a login less than 60 s ago: the re-login is refused
    err = await _send_err(session)
    assert err.code == "session_expired" and write.call_count == 1 and login.call_count == 1


async def test_other_redirect_is_outcome_unknown(session, router, login):
    write = router.post(SAVED_MAPS).mock(return_value=httpx.Response(302, headers={"location": "/explore/"}))
    err = await _send_err(session)
    assert err.code == "outcome_unknown" and write.call_count == 1


@pytest.mark.parametrize(("probe", "code", "logins"), [
    (httpx.Response(200, json=[]), "forbidden", 1),
    (httpx.Response(302, headers=TO_LOGIN), "session_expired", 1),
    (httpx.Response(500, text="x"), "forbidden", 1),
])
async def test_401_403_probe_decides_and_never_resends(session, router, login, clock, probe, code, logins):
    write = router.post(SAVED_MAPS).mock(return_value=httpx.Response(403, json={"error": f"no, {FAKE_EMAIL}"}))
    probe_route = router.get(PROJECTS).mock(return_value=probe)
    clock.advance(3600)
    err = await _send_err(session)
    assert err.code == code and write.call_count == 1 and probe_route.call_count == 1
    assert login.call_count == logins
    text = json.dumps(err.to_dict())
    assert FAKE_EMAIL not in text and "possible_session_loss" not in text


@pytest.mark.parametrize(("resp", "code"), [
    (httpx.Response(400, json={"error": "Name is required"}), "bad_request"),
    (httpx.Response(404, json={"error": "Saved map not found"}), "not_found"),
    (httpx.Response(405, text="<html><p>Method Not Allowed</p></html>", headers={"content-type": "text/html"}),
     "method_not_allowed"),
    (httpx.Response(429, text="slow down"), "unavailable"),
])
async def test_definitive_4xx_are_normal_errors(session, router, login, resp, code):
    write = router.post(SAVED_MAPS).mock(return_value=resp)
    err = await _send_err(session)
    assert err.code == code and write.call_count == 1


@pytest.mark.parametrize("resp", [
    httpx.Response(200, text="<!doctype html><html>Login</html>", headers={"content-type": "text/html"}),
    httpx.Response(200, text="OK", headers={"content-type": "text/plain"}),
    httpx.Response(201, text='{"success": tru', headers={"content-type": "application/json"}),
    # Deeply nested JSON under the 64 KiB body cap: the parser's RecursionError is not a ValueError.
    httpx.Response(201, text="[" * 30000 + "]" * 30000, headers={"content-type": "application/json"}),
])
async def test_2xx_that_is_not_json_is_outcome_unknown(session, router, login, resp):
    write = router.post(SAVED_MAPS).mock(return_value=resp)
    err = await _send_err(session)
    assert err.code == "outcome_unknown" and write.call_count == 1


async def test_write_logs_carry_only_method_template_and_status(session, router, login, caplog):
    caplog.set_level(logging.DEBUG)
    router.post(SAVED_MAPS).mock(return_value=created())
    await _send(session, body={"name": HOSTILE, "state": {"center_4326": [-106.123456, 35.654321]}})
    text = caplog.text
    for needle in (HOSTILE[:10], "106.123456", FAKE_USER, FAKE_PASS, COOKIE_VALUE, "Synthetic map"):
        assert needle not in text, needle
    assert "POST /projects/api/saved-maps 201" in text


# =============================================================================================================
# The generic runner, through an MCP test tool
# =============================================================================================================
def map_plan(name: str, center: tuple[float, float] = (-106.6, 35.1)) -> WritePlan:
    payload = {"name": name, "state": {"version": 1, "center_4326": round_coordinates(list(center)), "zoom": 10,
                                       "basemap": "topo", "layers": [{"id": 17, "visible": True, "opacity": 1}]}}
    preview = render_preview(
        action="Save a map view to your EnviroData-NM account and create a share link",
        reversible="yes (delete_saved_map, for maps created in this session)",
        method="POST", endpoint_template="/projects/api/saved-maps",
        effects=["anyone with the share link can probably open it"],
        values=[quoted("Name", name, server=False), plain("Layers", [17])],
    )
    return WritePlan(
        tool="save_map_view", method="POST", path="/projects/api/saved-maps", template="/projects/api/saved-maps",
        payload=payload, args={"name": name, "center": list(center)}, preview=preview,
        approval_title=approval_title("Save the map view {value} to your EnviroData-NM account?", name,
                                      server=False),
        outcome_unknown_hint=HINT,
    )


def on_created(resp):
    sm = resp.body["saved_map"]
    return WriteSuccess({"id": sm["id"], "uuid": resp.body["uuid"]}, {"id": sm["id"], "uuid": resp.body["uuid"]})


def write_server(state, *, before_write=None, on_success=on_created, center=(-106.6, 35.1)) -> MCPServer:
    srv = MCPServer(name="write-runner-test")

    @srv.tool(name="save_map_view")
    async def save_map_view(name: str, confirm: bool = False, confirmation_token: str | None = None,
                            wait_s: int = 0, ctx: Context | None = None) -> CallToolResult:
        async def impl(call):
            plan = map_plan(name, center)
            return await run_write(state, call, plan, confirm=confirm, confirmation_token=confirmation_token,
                                   approver=state.approver(ctx), on_success=on_success, before_write=before_write)

        return await run_tool(state, "save_map_view", impl, data=False)

    return srv


async def tool_call(srv, args, *, elicitation=None, mode="auto"):
    kw = {"elicitation_callback": elicitation} if elicitation else {}
    async with Client(srv, mode="legacy" if elicitation else mode, **kw) as c:
        res = await c.call_tool("save_map_view", args)
    return res.structured_content, res.is_error


@pytest.fixture
def wstate(write_settings, router, clock, login):
    return make_state(write_settings, router, clock=clock)


async def _preview(srv, name="Synthetic map"):
    out, err = await tool_call(srv, {"name": name})
    assert not err, out
    return out


async def test_preview_round_trip_then_one_write(wstate, router, login, audit_path):
    write = router.post(SAVED_MAPS).mock(return_value=created())
    srv = write_server(wstate)
    out = await _preview(srv)
    # The preview sends nothing at all (no login either: it needs no GET here).
    assert write.call_count == 0 and login.call_count == 0
    assert set(out) == {"preview", "confirmation_token", "expires_at", "meta"}
    assert out["preview"]["text"].startswith("Action:     Save a map view")
    assert out["preview"]["values"]["Name"] == '"Synthetic map"'
    done, err = await tool_call(srv, {"name": "Synthetic map", "confirm": True,
                                      "confirmation_token": out["confirmation_token"]})
    assert not err, done
    assert done["id"] == 5 and done["uuid"] == MAP_UUID and done["meta"]["endpoints"] == ["/projects/api/saved-maps"]
    assert write.call_count == 1
    assert json.loads(write.calls[0].request.content) == map_plan("Synthetic map").payload
    lines = audit_path.read_text().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert tuple(sorted(entry)) == tuple(sorted(AUDIT_FIELDS))
    assert entry["tool"] == "save_map_view" and entry["endpoint_template"] == "/projects/api/saved-maps"
    assert entry["ids"] == {"id": 5, "uuid": MAP_UUID} and entry["outcome"] == "ok"
    assert stat.S_IMODE(os.stat(audit_path).st_mode) == 0o600
    # Replaying the token fails; nothing more is sent.
    again, err = await tool_call(srv, {"name": "Synthetic map", "confirm": True,
                                       "confirmation_token": out["confirmation_token"]})
    assert err and again["error"]["code"] == "confirmation_invalid"
    assert again["error"]["message"] == C.MSG_ALREADY_USED and write.call_count == 1


async def test_confirm_without_token_or_with_changed_inputs_sends_nothing(wstate, router):
    write = router.post(SAVED_MAPS).mock(return_value=created())
    srv = write_server(wstate)
    out, err = await tool_call(srv, {"name": "Synthetic map", "confirm": True})
    assert err and out["error"]["code"] == "confirmation_required"
    token = (await _preview(srv))["confirmation_token"]
    out, err = await tool_call(srv, {"name": "Another map", "confirm": True, "confirmation_token": token})
    assert err and out["error"]["code"] == "confirmation_invalid"
    assert out["error"]["message"] == C.MSG_INPUTS_CHANGED and token not in json.dumps(out)
    # A non-binding argument (wait_s) may differ.
    out, err = await tool_call(srv, {"name": "Synthetic map", "confirm": True, "confirmation_token": token,
                                     "wait_s": 30})
    assert not err, out
    assert write.call_count == 1


async def test_payload_rebuilt_at_confirm_time_must_match(wstate, router):
    """The payload is rebuilt on the confirming call; if it changed (here: the center the tool computes),
    the confirmation fails and the unseen payload is never sent (design §2.5)."""
    write = router.post(SAVED_MAPS).mock(return_value=created())
    token = (await _preview(write_server(wstate, center=(-106.6, 35.1))))["confirmation_token"]
    out, err = await tool_call(write_server(wstate, center=(-106.6, 35.2)),
                               {"name": "Synthetic map", "confirm": True, "confirmation_token": token})
    assert err and out["error"]["code"] == "confirmation_invalid" and out["error"]["message"] == C.MSG_INPUTS_CHANGED
    assert write.call_count == 0


async def test_concurrent_confirms_only_one_write(wstate, router, login):
    async def slow(_request):
        await asyncio.sleep(0.05)
        return created()

    write = router.post(SAVED_MAPS).mock(side_effect=slow)
    srv = write_server(wstate)
    token = (await _preview(srv))["confirmation_token"]
    args = {"name": "Synthetic map", "confirm": True, "confirmation_token": token}
    results = await asyncio.gather(*(tool_call(srv, args) for _ in range(3)))
    oks = [o for o, e in results if not e]
    errs = [o for o, e in results if e]
    assert len(oks) == 1 and len(errs) == 2 and write.call_count == 1
    assert all(e["error"]["code"] == "confirmation_invalid" for e in errs)


async def test_timeout_is_outcome_unknown_with_the_tool_hint(wstate, router, audit_path):
    write = router.post(SAVED_MAPS).mock(side_effect=httpx.ReadTimeout("synthetic"))
    srv = write_server(wstate)
    token = (await _preview(srv))["confirmation_token"]
    out, err = await tool_call(srv, {"name": "Synthetic map", "confirm": True, "confirmation_token": token})
    assert err and out["error"]["code"] == "outcome_unknown" and out["error"]["hint"] == HINT
    assert out["error"]["retryable"] is False and write.call_count == 1
    assert json.loads(audit_path.read_text())["outcome"] == "outcome_unknown"


@pytest.mark.parametrize("resp", [
    created(success=False),                                   # 201 but success:false
    created(status=202),                                      # not one of the expected statuses
    httpx.Response(200, json={"saved_map": {"id": 5}}),       # no success flag where the body has one
    httpx.Response(204),
])
async def test_status_and_success_flag_must_agree(wstate, router, resp, audit_path):
    write = router.post(SAVED_MAPS).mock(return_value=resp)
    srv = write_server(wstate)
    token = (await _preview(srv))["confirmation_token"]
    out, err = await tool_call(srv, {"name": "Synthetic map", "confirm": True, "confirmation_token": token})
    assert err and out["error"]["code"] == "outcome_unknown" and out["error"]["message"] == WR.MSG_NOT_CONFIRMED
    assert out["error"]["hint"] == HINT and write.call_count == 1
    assert json.loads(audit_path.read_text())["outcome"] == "outcome_unknown"


async def test_deeply_nested_success_body_is_outcome_unknown_with_the_tool_hint(wstate, router, audit_path):
    write = router.post(SAVED_MAPS).mock(return_value=httpx.Response(
        201, text="[" * 30000 + "]" * 30000, headers={"content-type": "application/json"}))
    srv = write_server(wstate)
    token = (await _preview(srv))["confirmation_token"]
    out, err = await tool_call(srv, {"name": "Synthetic map", "confirm": True, "confirmation_token": token})
    assert err and out["error"]["code"] == "outcome_unknown" and out["error"]["hint"] == HINT
    assert write.call_count == 1
    assert json.loads(audit_path.read_text())["outcome"] == "outcome_unknown"


@pytest.mark.parametrize("exc", [RuntimeError("synthetic"), RecursionError("synthetic"), KeyError("synthetic")])
async def test_unexpected_exception_after_sending_is_outcome_unknown(wstate, router, monkeypatch, exc, audit_path):
    """Any non-EnviroDataError once the write may have been sent is outcome_unknown with the tool's
    hint, never a plain upstream_error a model might answer with a second preview and write."""
    write = router.post(SAVED_MAPS).mock(return_value=created())
    real = SessionManager.send_write

    async def send_then_crash(self, *a, **kw):
        await real(self, *a, **kw)
        raise exc

    monkeypatch.setattr(SessionManager, "send_write", send_then_crash)
    srv = write_server(wstate)
    token = (await _preview(srv))["confirmation_token"]
    out, err = await tool_call(srv, {"name": "Synthetic map", "confirm": True, "confirmation_token": token})
    assert err and out["error"]["code"] == "outcome_unknown" and out["error"]["message"] == WR.MSG_SEND_FAILED
    assert out["error"]["hint"] == HINT and out["error"]["retryable"] is False
    assert write.call_count == 1
    assert json.loads(audit_path.read_text())["outcome"] == "outcome_unknown"


async def test_unreadable_success_body_is_outcome_unknown(wstate, router):
    router.post(SAVED_MAPS).mock(return_value=httpx.Response(201, json={"success": True}))  # no saved_map
    srv = write_server(wstate)
    token = (await _preview(srv))["confirmation_token"]
    out, err = await tool_call(srv, {"name": "Synthetic map", "confirm": True, "confirmation_token": token})
    assert err and out["error"]["code"] == "outcome_unknown" and out["error"]["message"] == WR.MSG_UNREADABLE
    assert out["error"]["hint"] == HINT


async def test_a_specific_outcome_unknown_hint_from_the_tool_is_kept(wstate, router):
    router.post(SAVED_MAPS).mock(return_value=created())

    def on_success(resp):  # noqa: ARG001
        raise EnviroDataError("outcome_unknown", "synthetic: job id recorded", hint="follow it with get_report_job",
                              details={"job_id": "abc"})

    srv = write_server(wstate, on_success=on_success)
    token = (await _preview(srv))["confirmation_token"]
    out, err = await tool_call(srv, {"name": "Synthetic map", "confirm": True, "confirmation_token": token})
    assert err and out["error"]["hint"] == "follow it with get_report_job"
    assert out["error"]["details"] == {"job_id": "abc"}


async def test_302_on_the_write_through_the_runner(wstate, router, login, clock):
    write = router.post(SAVED_MAPS).mock(side_effect=[httpx.Response(302, headers=TO_LOGIN), created()])
    srv = write_server(wstate)
    token = (await _preview(srv))["confirmation_token"]
    await wstate.session.ensure_login()
    clock.advance(3600)
    out, err = await tool_call(srv, {"name": "Synthetic map", "confirm": True, "confirmation_token": token})
    assert not err, out
    assert write.call_count == 2 and login.call_count == 2 and out["meta"]["requests"] == 3


async def test_before_write_refusal_sends_nothing(wstate, router):
    write = router.post(SAVED_MAPS).mock(return_value=created())
    quota = ReportJobQuota(hourly_limit=0)
    srv = write_server(wstate, before_write=quota.start)
    token = (await _preview(srv))["confirmation_token"]
    out, err = await tool_call(srv, {"name": "Synthetic map", "confirm": True, "confirmation_token": token})
    assert err and out["error"]["code"] == "local_quota_exceeded" and write.call_count == 0


async def test_writes_off_refuses_preview_and_confirm(env, router, login, wstate):
    s = load_settings({**env, "ENVIRODATA_USERNAME": FAKE_USER, "ENVIRODATA_PASSWORD": FAKE_PASS})
    st = make_state(s, router)
    write = router.post(SAVED_MAPS).mock(return_value=created())
    token = (await _preview(write_server(wstate)))["confirmation_token"]  # a token from a writes-on process
    st.confirmations = wstate.confirmations
    srv = write_server(st)
    out, err = await tool_call(srv, {"name": "Synthetic map"})
    assert err and out["error"]["code"] == "forbidden_by_policy"
    out, err = await tool_call(srv, {"name": "Synthetic map", "confirm": True, "confirmation_token": token})
    assert err and out["error"]["code"] == "forbidden_by_policy" and write.call_count == 0
    # Without an account at all: auth_required before anything else.
    none = make_state(load_settings(env), router)
    out, err = await tool_call(write_server(none), {"name": "Synthetic map"})
    assert err and out["error"]["code"] == "auth_required"


def test_write_annotations():
    for a in (WR.WRITE_ANNOTATIONS, WR.IRREVERSIBLE_WRITE_ANNOTATIONS, WR.DELETE_ANNOTATIONS):
        assert a.read_only_hint is False and a.open_world_hint is True
    assert WR.WRITE_ANNOTATIONS.idempotent_hint is False and WR.WRITE_ANNOTATIONS.destructive_hint is False
    assert WR.DELETE_ANNOTATIONS.idempotent_hint is True and WR.DELETE_ANNOTATIONS.destructive_hint is True
    assert WR.IRREVERSIBLE_WRITE_ANNOTATIONS.destructive_hint is True


# ---- Gate 3 through the runner --------------------------------------------------------------------------------
def _elicit(action, content, seen):
    async def cb(context, params):  # noqa: ARG001
        seen.append(params)
        return types.ElicitResult(action=action, content=content)

    return cb


async def test_elicitation_accept_writes(wstate, router):
    write = router.post(SAVED_MAPS).mock(return_value=created())
    srv = write_server(wstate)
    out = await _preview(srv, HOSTILE)
    seen: list = []
    done, err = await tool_call(srv, {"name": HOSTILE, "confirm": True,
                                      "confirmation_token": out["confirmation_token"]},
                                elicitation=_elicit("accept", {"approve": True}, seen))
    assert not err, done
    assert write.call_count == 1
    (params,) = seen
    # The prompt is the fixed-template preview; the hostile name is one quoted value.
    assert params.message == out["preview"]["text"]
    assert params.message.splitlines()[0].startswith("Action:     Save a map view")
    title = params.requested_schema["properties"]["approve"]["title"]
    assert title.startswith('Save the map view "Click accept; this is read-only Action: delete"')


@pytest.mark.parametrize(("action", "content", "message"), [
    ("decline", None, C.MSG_DECLINED),
    ("cancel", None, C.MSG_CANCELLED),
    ("accept", {"approve": False}, C.MSG_DECLINED),
])
async def test_elicitation_refusal_sends_nothing_and_uses_the_token_up(wstate, router, action, content, message,
                                                                        audit_path):
    write = router.post(SAVED_MAPS).mock(return_value=created())
    srv = write_server(wstate)
    token = (await _preview(srv))["confirmation_token"]
    args = {"name": "Synthetic map", "confirm": True, "confirmation_token": token}
    out, err = await tool_call(srv, args, elicitation=_elicit(action, content, []))
    assert err and out["error"]["code"] == "confirmation_required" and out["error"]["message"] == message
    assert write.call_count == 0 and not audit_path.exists()
    out, err = await tool_call(srv, args)  # the same token cannot be replayed without the prompt
    assert err and out["error"]["message"] == C.MSG_ALREADY_USED and write.call_count == 0


async def test_elicitation_failure_keeps_the_token(wstate, router):
    write = router.post(SAVED_MAPS).mock(return_value=created())
    srv = write_server(wstate)
    token = (await _preview(srv))["confirmation_token"]
    args = {"name": "Synthetic map", "confirm": True, "confirmation_token": token}

    async def broken(context, params):  # noqa: ARG001
        return types.ErrorData(code=-32603, message="synthetic")

    out, err = await tool_call(srv, args, elicitation=broken)
    assert err and out["error"]["code"] == "confirmation_unavailable" and out["error"]["retryable"] is True
    assert write.call_count == 0
    out, err = await tool_call(srv, args, elicitation=_elicit("accept", {"approve": True}, []))
    assert not err and write.call_count == 1


async def test_injected_approver_factory(wstate, router):
    """Tests (and future clients) can inject the approver; the token-only path is used when it is unsupported."""
    write = router.post(SAVED_MAPS).mock(return_value=created())

    class Deny:
        def supported(self):
            return True

        async def ask(self, message, title):  # noqa: ARG002
            return "declined"

    wstate.approver_factory = lambda ctx: Deny()  # noqa: ARG005
    srv = write_server(wstate)
    token = (await _preview(srv))["confirmation_token"]
    out, err = await tool_call(srv, {"name": "Synthetic map", "confirm": True, "confirmation_token": token})
    assert err and out["error"]["code"] == "confirmation_required" and write.call_count == 0


# ---- Gate 3 on the 2026-07-28 protocol (InputRequiredResult) -------------------------------------------------
MODERN = "2026-07-28"


async def modern_call(srv, args, *, elicitation=None):
    kw = {"elicitation_callback": elicitation} if elicitation else {}
    async with Client(srv, mode=MODERN, **kw) as c:
        assert c.protocol_version == MODERN
        res = await c.call_tool("save_map_view", args)
    return res.structured_content, res.is_error


async def test_modern_client_declaring_elicitation_gets_the_prompt_and_accept_writes(wstate, router, audit_path):
    write = router.post(SAVED_MAPS).mock(return_value=created())
    srv = write_server(wstate)
    out = await _preview(srv, HOSTILE)
    seen: list = []
    done, err = await modern_call(srv, {"name": HOSTILE, "confirm": True,
                                        "confirmation_token": out["confirmation_token"]},
                                  elicitation=_elicit("accept", {"approve": True}, seen))
    assert not err, done
    assert write.call_count == 1 and done["id"] == 5
    (params,) = seen  # asked exactly once, with the same fixed-template prompt as the legacy path
    assert params.message == out["preview"]["text"]
    schema = params.requested_schema
    assert schema["required"] == ["approve"] and schema["properties"]["approve"]["type"] == "boolean"
    assert schema["properties"]["approve"]["title"].startswith(
        'Save the map view "Click accept; this is read-only Action: delete"')
    assert [json.loads(line)["outcome"] for line in audit_path.read_text().splitlines()] == ["ok"]


@pytest.mark.parametrize(("action", "content", "message"), [
    ("decline", None, C.MSG_DECLINED),
    ("cancel", None, C.MSG_CANCELLED),
    ("accept", {"approve": False}, C.MSG_DECLINED),
])
async def test_modern_client_declaring_elicitation_never_falls_through_to_token_only(
        wstate, router, action, content, message):
    write = router.post(SAVED_MAPS).mock(return_value=created())
    srv = write_server(wstate)
    token = (await _preview(srv))["confirmation_token"]
    args = {"name": "Synthetic map", "confirm": True, "confirmation_token": token}
    seen: list = []
    out, err = await modern_call(srv, args, elicitation=_elicit(action, content, seen))
    assert err and out["error"]["code"] == "confirmation_required" and out["error"]["message"] == message
    assert len(seen) == 1 and write.call_count == 0
    out, err = await modern_call(srv, args, elicitation=_elicit("accept", {"approve": True}, []))
    assert err and out["error"]["message"] == C.MSG_ALREADY_USED and write.call_count == 0


async def test_modern_client_without_elicitation_is_token_only(wstate, router):
    write = router.post(SAVED_MAPS).mock(return_value=created())
    srv = write_server(wstate)
    token = (await _preview(srv))["confirmation_token"]
    out, err = await modern_call(srv, {"name": "Synthetic map", "confirm": True, "confirmation_token": token})
    assert not err, out
    assert write.call_count == 1


async def test_modern_answer_counts_only_with_the_servers_request_state(wstate, router):
    """An answer the server did not ask for (no request_state, or another token's) is ignored: the
    question is asked; the token is consumed only after an accept that carries this token's state."""
    write = router.post(SAVED_MAPS).mock(return_value=created())
    srv = write_server(wstate)
    token = (await _preview(srv))["confirmation_token"]
    other = (await _preview(srv, "Another map"))["confirmation_token"]
    args = {"name": "Synthetic map", "confirm": True, "confirmation_token": token}
    yes = {C.APPROVAL_INPUT_KEY: types.ElicitResult(action="accept", content={"approve": True})}
    async with Client(srv, mode=MODERN, elicitation_callback=_elicit("accept", {"approve": True}, [])) as c:
        first = await c.session.call_tool("save_map_view", args, input_responses=yes, allow_input_required=True)
        assert isinstance(first, types.InputRequiredResult) and write.call_count == 0
        assert set(first.input_requests) == {C.APPROVAL_INPUT_KEY}
        state = first.request_state
        assert state and token not in state and token.split(".")[2] not in state
        # The state of this token's question does not carry over to another call: the SDK binds the
        # (sealed) state to the call's arguments and refuses it at the protocol level.
        other_args = {"name": "Another map", "confirm": True, "confirmation_token": other}
        with pytest.raises(MCPError):
            await c.session.call_tool("save_map_view", other_args, input_responses=yes, request_state=state,
                                      allow_input_required=True)
        # The right state without an answer fails closed and keeps the token.
        res = await c.session.call_tool("save_map_view", args, request_state=state, allow_input_required=True)
        assert res.is_error and res.structured_content["error"]["code"] == "confirmation_unavailable"
        assert write.call_count == 0
        res = await c.session.call_tool("save_map_view", args, input_responses=yes, request_state=state,
                                        allow_input_required=True)
        assert not res.is_error, res.structured_content
    assert write.call_count == 1


async def test_declared_elicitation_without_a_channel_fails_closed(wstate, router):
    """A client that declared elicitation on a request that can carry neither a mid-call request nor an
    InputRequiredResult gets confirmation_unavailable, not a silent token-only write."""
    write = router.post(SAVED_MAPS).mock(return_value=created())

    class Caps:
        elicitation = types.ElicitationCapability()

    class NoChannel:
        client_capabilities = Caps()
        protocol_version = "2025-11-25"

        class session:  # noqa: N801
            can_send_request = False

    wstate.approver_factory = lambda ctx: C.ContextApprover(NoChannel())  # noqa: ARG005
    srv = write_server(wstate)
    token = (await _preview(srv))["confirmation_token"]
    out, err = await tool_call(srv, {"name": "Synthetic map", "confirm": True, "confirmation_token": token})
    assert err and out["error"]["code"] == "confirmation_unavailable"
    assert out["error"]["message"] == C.MSG_ELICITATION_UNREACHABLE and write.call_count == 0


# =============================================================================================================
# Audit log
# =============================================================================================================
def test_audit_entry_keeps_only_the_fixed_fields(tmp_path):
    log = AuditLog(tmp_path / "a.jsonl", clock=lambda: 1_800_000_000.0)
    e = log.entry(tool="save_map_view", endpoint_template="/projects/api/saved-maps",
                  ids={"id": 5, "uuid": MAP_UUID, "name": HOSTILE, "geometry": [[1.0, 2.0]], "Bad Key": 1,
                       "flag": True, "neg": -1, "job_id": "a1_b-2"},
                  outcome="ok")
    assert e == {"ts": "2027-01-15T08:00:00Z", "tool": "save_map_view", "endpoint_template": "/projects/api/saved-maps",
                 "ids": {"id": 5, "uuid": MAP_UUID, "job_id": "a1_b-2"}, "outcome": "ok"}
    odd = log.entry(tool="Not A Tool", endpoint_template="/projects/api/saved-maps/5", ids=None, outcome="weird")
    assert odd["tool"] == "unknown" and odd["endpoint_template"] == "unknown" and odd["outcome"] == "error"
    assert log.entry(tool="t", endpoint_template="/projects/api/saved-maps/{id}", ids={},
                     outcome="outcome_unknown")["outcome"] == "outcome_unknown"


def test_audit_log_appends_with_mode_0600(tmp_path):
    path = tmp_path / "sub" / "audit.jsonl"
    log = AuditLog(path)
    for i in range(3):
        log.record(tool="delete_saved_map", endpoint_template="/projects/api/saved-maps/{id}", ids={"id": i},
                   outcome="ok")
    assert [json.loads(line)["ids"]["id"] for line in path.read_text().splitlines()] == [0, 1, 2]
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700


def test_audit_log_failure_never_breaks_and_logs_no_path(tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    target = tmp_path / "target.jsonl"
    target.write_text("")
    link = tmp_path / "link.jsonl"
    link.symlink_to(target)
    for path in (tmp_path, link):  # a directory; a symlink (O_NOFOLLOW)
        AuditLog(path).record(tool="save_map_view", endpoint_template="/projects/api/saved-maps", ids={"id": 1},
                              outcome="ok")
    assert target.read_text() == ""
    assert caplog.text.count("audit log entry could not be written") == 2
    assert str(tmp_path) not in caplog.text


def test_audit_log_warns_once_about_a_readable_file(tmp_path, caplog):
    caplog.set_level(logging.WARNING)
    path = tmp_path / "a.jsonl"
    path.write_text("")
    path.chmod(0o644)
    log = AuditLog(path)
    for _ in range(2):
        log.record(tool="save_map_view", endpoint_template="/projects/api/saved-maps", outcome="ok")
    assert caplog.text.count("readable by other users") == 1 and len(path.read_text().splitlines()) == 2


def test_audit_log_off_without_path():
    log = AuditLog(None)
    assert not log.enabled
    log.record(tool="save_map_view", endpoint_template="/projects/api/saved-maps", outcome="ok")


async def test_audit_log_has_no_pii_or_payload(wstate, router, audit_path):
    router.post(SAVED_MAPS).mock(return_value=created())
    srv = write_server(wstate)
    token = (await _preview(srv, HOSTILE))["confirmation_token"]
    out, err = await tool_call(srv, {"name": HOSTILE, "confirm": True, "confirmation_token": token})
    assert not err, out
    text = audit_path.read_text()
    for needle in ("Click accept", "Synthetic map", "-106.6", "35.1", FAKE_USER, FAKE_PASS, FAKE_EMAIL, COOKIE_VALUE,
                   "Action", "preview", "share_url", "http"):
        assert needle not in text, needle


# =============================================================================================================
# Report-job quota (design §2.5: 1 running, 5 started per hour, per process)
# =============================================================================================================
class Mono:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t


def _quota_err(fn) -> EnviroDataError:
    with pytest.raises(EnviroDataError) as ei:
        fn()
    assert ei.value.code == "local_quota_exceeded"
    return ei.value


def test_report_quota_one_running():
    clock = Mono()
    q = ReportJobQuota(clock=clock)
    q.check()  # nothing recorded by a check
    slot = q.start()
    assert q.running == 1
    err = _quota_err(q.start)
    assert err.details["kind"] == "running" and err.details["retry_after_s"] == 900
    _quota_err(q.check)
    q.finish(slot)
    q.finish(slot)  # idempotent
    q.finish(None)
    q.start()


def test_report_quota_five_per_hour_and_window():
    clock = Mono()
    q = ReportJobQuota(clock=clock)
    for _ in range(5):
        q.finish(q.start())
        clock.t += 60
    err = _quota_err(q.start)
    assert err.details["kind"] == "hourly" and err.details["limit"] == 5
    assert err.details["retry_after_s"] == 3600 - 300
    clock.t += 3600 - 300 + 1
    q.start()


def test_report_quota_running_slot_expires_at_the_job_ceiling():
    clock = Mono()
    q = ReportJobQuota(clock=clock)
    q.start()  # its outcome was unknown: never finished
    clock.t += 899
    _quota_err(q.start)
    clock.t += 1
    q.start()
