"""whoami (design §6, §9.2), registration gating and the startup report (M2)."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from mcp import Client

from envirodata_mcp.client.throttle import NullThrottle
from envirodata_mcp.config import load_settings, startup_report
from envirodata_mcp.server import DESC, EXTRA_NOTES, SPEC_DESC, build_server, build_state
from envirodata_mcp.tools.whoami import ADVICE
from tests.conftest import _no_sleep
from tests.unit.test_session import (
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


@pytest.fixture
def auth_settings(env):
    return load_settings({**env, "ENVIRODATA_USERNAME": FAKE_USER, "ENVIRODATA_PASSWORD": FAKE_PASS})


async def _whoami(server, args=None):
    async with Client(server) as c:
        res = await c.call_tool("whoami", args or {})
    assert not res.is_error, res.content[0].text[:300]
    return res.structured_content


def _no_identity(out):
    text = json.dumps(out)
    for needle in (FAKE_USER, FAKE_PASS, FAKE_EMAIL, "@"):
        assert needle not in text, needle


def test_whoami_description_is_verbatim():
    assert SPEC_DESC["whoami"] == _spec_descriptions()["whoami"]
    assert DESC["whoami"] == SPEC_DESC["whoami"] and "whoami" not in EXTRA_NOTES


async def test_whoami_not_configured(settings, router):
    server = build_server(settings, state=build_state(settings, throttle=NullThrottle()))
    async with Client(server) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
        res = await c.call_tool("whoami", {"check": True})
    assert tools["whoami"].annotations.read_only_hint is True and tools["whoami"].annotations.open_world_hint
    out = res.structured_content
    assert out["configured"] is False and out["logged_in"] is False and out["checked"] is False
    assert out["tiers"] == {"account": False, "writes": False, "project_writes": False}
    assert out["flag_sources"]["credentials"] == "none"
    assert any("No EnviroData-NM account is configured" in n for n in out["notes"])
    assert out["advice"] == ADVICE and out["user_id"] is None and out["roles"] == []
    assert out["meta"]["requests"] == 0 and len(router.calls) == 0


async def test_whoami_configured_without_check_sends_nothing(auth_settings, router):
    server = build_server(auth_settings, state=build_state(auth_settings, throttle=NullThrottle()))
    out = await _whoami(server)
    assert out["configured"] is True and out["logged_in"] is False and out["checked"] is False
    assert out["tiers"]["account"] is True and out["tiers"]["writes"] is False
    assert out["flag_sources"]["credentials"] == "process env"
    assert out["flag_sources"]["ENVIRODATA_ENABLE_WRITES"] == "default"
    assert len(router.calls) == 0
    _no_identity(out)


async def test_whoami_check_logs_in_and_probes(auth_settings, router):
    clock = FakeClock()
    state = build_state(auth_settings, throttle=NullThrottle(), sleep=_no_sleep, clock=clock)
    login = router.post(LOGIN).mock(return_value=login_ok(uid=77))
    probe = router.get(PROJECTS).mock(return_value=httpx.Response(200, json=[]))
    server = build_server(auth_settings, state=state)
    out = await _whoami(server, {"check": True})
    assert out["configured"] is True and out["logged_in"] is True and out["checked"] is True
    assert out["check_error"] is None and out["user_id"] == 77 and out["roles"] == ["user"]
    assert out["session_age_s"] == 0.0 and out["meta"]["requests"] == 2
    assert login.call_count == 1 and probe.call_count == 1
    _no_identity(out)
    clock.advance(12.5)
    out = await _whoami(server)  # cached state; no request
    assert out["logged_in"] is True and out["session_age_s"] == 12.5 and login.call_count == 1
    assert probe.call_count == 1


async def test_whoami_check_relogs_in_when_probe_shows_loss(auth_settings, router):
    clock = FakeClock()
    state = build_state(auth_settings, throttle=NullThrottle(), sleep=_no_sleep, clock=clock)
    login = router.post(LOGIN).mock(return_value=login_ok())
    router.get(PROJECTS).mock(side_effect=[httpx.Response(200, json=[]), httpx.Response(302, headers=TO_LOGIN),
                                           httpx.Response(200, json=[])])
    server = build_server(auth_settings, state=state)
    assert (await _whoami(server, {"check": True}))["logged_in"] is True
    clock.advance(3600)
    out = await _whoami(server, {"check": True})
    assert out["logged_in"] is True and out["check_error"] is None and login.call_count == 2


async def test_whoami_check_reports_failed_login(auth_settings, router):
    clock = FakeClock()
    state = build_state(auth_settings, throttle=NullThrottle(), sleep=_no_sleep, clock=clock)
    router.post(LOGIN).mock(return_value=httpx.Response(401, json={"error": f"no such user {FAKE_USER}"}))
    server = build_server(auth_settings, state=state)
    out = await _whoami(server, {"check": True})
    assert out["logged_in"] is False and out["checked"] is True and out["check_error"] == "auth_failed"
    _no_identity(out)
    for _ in range(2):
        clock.advance(61)
        out = await _whoami(server, {"check": True})
    assert out["account_disabled"] is True and out["tiers"]["account"] is False
    assert any("disabled" in n for n in out["notes"])
    clock.advance(61)
    out = await _whoami(server, {"check": True})
    assert out["checked"] is False  # disabled: no further login attempt


async def test_whoami_reports_flags_and_writes_tier(env, router):
    s = load_settings({**env, "ENVIRODATA_USERNAME": FAKE_USER, "ENVIRODATA_PASSWORD": FAKE_PASS,
                       "ENVIRODATA_ENABLE_WRITES": "1", "ENVIRODATA_ENABLE_HIDDEN_TABLES": "1"})
    out = await _whoami(build_server(s, state=build_state(s, throttle=NullThrottle())))
    # M3: the flag plus an account registers the tier-A write tools.
    assert out["tiers"]["writes"] is True and out["tiers"]["project_writes"] is False
    assert out["hidden_tables_enabled"] is True
    assert out["flag_sources"]["ENVIRODATA_ENABLE_WRITES"] == "process env"
    assert any("Write tools are enabled" in n for n in out["notes"])
    assert out["advice"] == ADVICE


async def test_whoami_writes_flag_without_account_is_off(env, router):
    s = load_settings({**env, "ENVIRODATA_ENABLE_WRITES": "1"})
    out = await _whoami(build_server(s, state=build_state(s, throttle=NullThrottle())))
    assert out["tiers"] == {"account": False, "writes": False, "project_writes": False}
    assert any("need an EnviroData-NM account" in n for n in out["notes"])
    t = load_settings({**env, "ENVIRODATA_TESTING": "1", "ENVIRODATA_ENABLE_WRITES": "1"})
    out = await _whoami(build_server(t, state=build_state(t, throttle=NullThrottle())))
    assert out["tiers"]["writes"] is False


async def test_whoami_writes_off_without_flag(auth_settings, router):
    out = await _whoami(build_server(auth_settings, state=build_state(auth_settings, throttle=NullThrottle())))
    assert out["tiers"]["writes"] is False
    assert not any("rite tools" in n or "ENVIRODATA_ENABLE_WRITES" in n for n in out["notes"])


async def test_whoami_env_file_source_has_no_path(tmp_path, env, router):
    f = tmp_path / "creds.env"
    f.write_text(f"ENVIRODATA_USERNAME={FAKE_USER}\nENVIRODATA_PASSWORD={FAKE_PASS}\n")
    f.chmod(0o600)
    s = load_settings({**env, "ENVIRODATA_ENV_FILE": str(f)})
    out = await _whoami(build_server(s, state=build_state(s, throttle=NullThrottle())))
    assert out["flag_sources"]["credentials"] == "env file" and str(tmp_path) not in json.dumps(out)


async def test_whoami_rejects_bad_arguments_with_structured_error(settings, router):
    server = build_server(settings, state=build_state(settings, throttle=NullThrottle()))
    async with Client(server) as c:
        res = await c.call_tool("whoami", {"check": "not-a-bool-value"})
    assert res.is_error and res.structured_content["error"]["code"] == "invalid_input"
    assert "not-a-bool-value" not in res.content[0].text


async def test_account_session_only_with_credentials(settings, auth_settings, router):
    assert build_state(settings, throttle=NullThrottle()).session is None
    st = build_state(auth_settings, throttle=NullThrottle())
    assert st.session is not None and st.session.client is not st.client
    assert st.client.enabled_tiers == frozenset({"public"})


def test_startup_report_account_and_writes_lines(env):
    s = load_settings({**env, "ENVIRODATA_USERNAME": FAKE_USER, "ENVIRODATA_PASSWORD": FAKE_PASS,
                       "ENVIRODATA_ENABLE_WRITES": "1"})
    rep = startup_report(s)
    assert "tier account: on: credentials configured; account tools on (credentials: process env)" in rep
    assert "tier writes: on: tier-A write tools registered (ENVIRODATA_ENABLE_WRITES=1, process env)" in rep
    assert FAKE_USER not in rep and FAKE_PASS not in rep
    off = startup_report(load_settings(env))
    assert "tier account: off (no credentials) (credentials: none)" in off
    assert "tier writes: off (ENVIRODATA_ENABLE_WRITES=0, default)" in off
    assert "write options: delete any saved map off (default); audit log off" in off
    audit = str(Path(env["HOME"]) / "audit.jsonl")
    opts = startup_report(load_settings({**env, "ENVIRODATA_ALLOW_DELETE_ANY_SAVED_MAP": "1",
                                         "ENVIRODATA_AUDIT_LOG": audit}))
    assert "write options: delete any saved map on (process env); audit log on" in opts
    assert audit not in opts  # the path is not printed
    no_account = startup_report(load_settings({**env, "ENVIRODATA_ENABLE_WRITES": "1"}))
    assert "tier writes: off: needs an account (ENVIRODATA_ENABLE_WRITES=1, process env)" in no_account
    testing = startup_report(load_settings({**env, "ENVIRODATA_TESTING": "1"}))
    assert "tier account: off (testing mode)" in testing
