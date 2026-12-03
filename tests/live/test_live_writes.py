"""Opt-in live check of the M3 saved-map write path (design §2.5, §7.1, §12 M3; eval-auth §10).

Run with::

    ENVIRODATA_LIVE=1 ENVIRODATA_LIVE_AUTH=1 ENVIRODATA_LIVE_WRITES=1 \\
        ENVIRODATA_ENV_FILE=/absolute/path/to/envirodata.env \\
        uv run pytest -m live tests/live/test_live_writes.py

Skipped unless all three flags are set **and** an account is configured through the normal
configuration path (``load_settings()``), with testing mode off. The write tier is switched on in
this test's own settings (``ENVIRODATA_ENABLE_WRITES=1`` in a copy of the environment), never in
``os.environ``.

Scope is exactly the approved saved-map round trip; **no report job, no project update, no
template**. It creates one temporary saved map in the configured account and deletes it again:

1. The public catalog is built once (9 anonymous GETs) so ``save_map_view`` can send the web
   map's full layer state.
2. ``save_map_view`` preview (no request); ``list_saved_maps`` (login + one GET) records the maps
   that exist before the save; then confirm with the token, approved through an elicitation prompt
   that this test answers (``ENVIRODATA_LIVE_WRITES=1`` is the human's approval):
   ``POST /projects/api/saved-maps``. The map is named ``mcp-live-test (temporary)``.
3. ``get_saved_map`` on the returned uuid through a **separate anonymous server** (no account, its
   own HTTP client): the by-uuid read is public (one GET).
4. ``list_saved_maps`` shows the map (one GET).
5. ``delete_saved_map`` preview (no request), then confirm: ``DELETE /projects/api/saved-maps/{id}``.
6. ``list_saved_maps`` no longer shows it (one GET), and the anonymous by-uuid read gives
   ``not_found`` (one GET).
7. Logout (one POST).

About 18 requests at 1 req/s in total: 9 public catalog GETs plus 9 for the round trip.

**Cleanup.** If the map was created and not deleted (any failure after step 2), the ``finally``
block deletes it: through ``delete_saved_map`` (preview + confirm) and, if that fails, with one
direct ``DELETE`` through the session's single-send write path. If the save confirm itself failed
after it was sent (``outcome_unknown`` after a timeout, an unreadable answer, ...), the map may
exist without a known id: ``list_saved_maps`` is read once more and every map named as above that
was not there before the save is deleted the same way. If any of this fails, the test fails with a
fixed message telling you to check for and delete the map named above on the EnviroData-NM
projects page.

**PII scan** (the same helpers as ``test_live_account.py``): every tool result, stdout, stderr and
the captured log records must not contain the configured username, an email address, a session
cookie value or a cookie header marker. Failures use fixed messages and never print the values.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
from typing import Any

import mcp_types as types
import pytest
from mcp import Client

from envirodata_mcp.client.errors import EnviroDataError
from envirodata_mcp.client.session import write_permit
from envirodata_mcp.config import load_settings
from envirodata_mcp.logging_setup import configure_logging
from envirodata_mcp.server import build_server, build_state
from envirodata_mcp.tools.writes import ui_layers
from tests.live.test_live_account import _require, _scan

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(
        os.environ.get("ENVIRODATA_LIVE") != "1" or os.environ.get("ENVIRODATA_LIVE_AUTH") != "1"
        or os.environ.get("ENVIRODATA_LIVE_WRITES") != "1",
        reason="set ENVIRODATA_LIVE=1, ENVIRODATA_LIVE_AUTH=1 and ENVIRODATA_LIVE_WRITES=1 (and configure an "
               "account) to run",
    ),
]

MAP_NAME = "mcp-live-test (temporary)"
PREFERRED_LAYER = "air_facilities_major_title_v"
CENTER = [-106.65, 35.08]  # Albuquerque, lon/lat
ZOOM = 11
SHARE_PREFIX = "https://envirodata-nm.unm.edu/explore/?map="
APPROVAL_PHRASE = "Save the map view"
DELETE_PHRASE = "Permanently delete saved map"


def _pick_layer(records: list[Any]) -> int:
    """A web-map layer id: the preferred layer when it is a UI layer, otherwise the first one."""
    layers = ui_layers(records)
    _require(bool(layers), "the catalog has no web-map layers")
    for rec in layers:
        if rec.name == PREFERRED_LAYER:
            return rec.id
    return layers[0].id


async def test_live_m3_saved_map_round_trip(capfd, caplog):
    base = load_settings()
    if not base.has_credentials or base.testing:
        pytest.skip("no account configured (process env or ENVIRODATA_ENV_FILE), or testing mode is on")
    # The write tier for this test only: the same configuration with the flag on, os.environ untouched.
    settings = load_settings({**os.environ, "ENVIRODATA_ENABLE_WRITES": "1"})
    _require(settings.tiers()["writes"], "the write tier did not turn on")
    anon_settings = dataclasses.replace(settings, username=None, password=None, credentials_source=None,
                                        enable_writes=False)
    _require(not anon_settings.tiers()["account"], "the anonymous settings still have an account")
    username = settings.username.get_secret_value() if settings.username else ""

    configure_logging("DEBUG")
    root = logging.getLogger()
    root.addHandler(caplog.handler)
    caplog.handler.setLevel(logging.DEBUG)
    results: list[str] = []
    cookies: set[str] = set()
    prompts: list[str] = []

    state = build_state(settings)
    anon_state = build_state(anon_settings)
    session = state.session
    created_id: int | None = None
    created_uuid: str | None = None
    deleted = False
    cleanup_failed = False
    save_sent = False  # the save confirm went out: a map may exist even without a known id
    before_ids: set[int] = set()
    left_over: list[int] = []  # maps found after a failed save confirm, still to delete
    left_over_unknown = False  # a failed save confirm, and the list could not be read afterwards

    async def approve(context, params):  # noqa: ARG001 - the opt-in flag is the human approval
        prompts.append(params.requested_schema["properties"]["approve"]["title"])
        return types.ElicitResult(action="accept", content={"approve": True})

    def remember_cookies() -> None:
        if session is not None:
            cookies.update(c.value for c in session.client.http.cookies.jar if c.value and len(c.value) >= 8)

    def record(res: types.CallToolResult) -> dict:
        out = res.structured_content or {}
        results.append(json.dumps(out))
        results.extend(getattr(part, "text", "") for part in res.content)
        return out

    async def run(c: Client, name: str, args: dict, *, error: str | None = None) -> dict:
        res = await c.call_tool(name, args)
        out = record(res)
        if error is None:
            _require(not res.is_error, f"{name} failed")
        else:
            code = (out.get("error") or {}).get("code")
            _require(bool(res.is_error) and code == error, f"{name} did not return {error}")
        return out

    async def delete_via_tool(c: Client, map_id: int) -> dict:
        pre = await run(c, "delete_saved_map", {"map_id": map_id})
        _require(bool(pre.get("confirmation_token")), "delete_saved_map: no confirmation token")
        return await run(c, "delete_saved_map", {"map_id": map_id, "confirm": True,
                                                 "confirmation_token": pre["confirmation_token"]})

    async def cleanup_via_tool(c: Client, map_id: int) -> bool:
        """Delete a left-over map through the tool; True when it is gone (already gone counts)."""
        try:
            pre = await c.call_tool("delete_saved_map", {"map_id": map_id})
            token = (pre.structured_content or {}).get("confirmation_token")
            if pre.is_error or not token:
                return False
            res = await c.call_tool("delete_saved_map", {"map_id": map_id, "confirm": True,
                                                         "confirmation_token": token})
            out = res.structured_content or {}
            results.append(json.dumps(out))
            return out.get("deleted") is True or (out.get("error") or {}).get("code") == "not_found"
        except Exception:  # noqa: BLE001 - fall back to the direct request
            return False

    async def find_left_over(c: Client) -> list[int] | None:
        """After a failed save confirm: maps named MAP_NAME that were not there before the save (None when
        the list cannot be read)."""
        try:
            res = await c.call_tool("list_saved_maps", {})
        except Exception:  # noqa: BLE001 - reported with a fixed message
            return None
        out = record(res)
        if res.is_error:
            return None
        return [m["id"] for m in out.get("maps", []) if isinstance(m.get("id"), int) and m["id"] not in before_ids
                and (m.get("untrusted_text") or {}).get("name") == MAP_NAME]

    failure: BaseException | None = None
    try:
        _require(session is not None and state.writes_enabled, "the write tools are not enabled")
        _require(anon_state.session is None, "the anonymous server has an account")
        server = build_server(settings, state=state)
        anon_server = build_server(anon_settings, state=anon_state)
        anon_state.catalog = state.catalog  # share the built catalog: no second 9-GET build

        # 1. The public catalog (needed for the web map's full layer state).
        layer_id = _pick_layer((await state.catalog.get()).layers)

        async with Client(server, mode="legacy", elicitation_callback=approve) as c:
            try:
                names = {t.name for t in (await c.list_tools()).tools}
                _require({"save_map_view", "delete_saved_map", "list_saved_maps"} <= names,
                         "the saved-map write tools are not registered")

                # 2. save_map_view: preview, then confirm with the token.
                args = {"name": MAP_NAME, "layers": [{"layer": layer_id}], "center": CENTER, "zoom": ZOOM,
                        "basemap": "topo"}
                pre = await run(c, "save_map_view", args)
                _require(bool(pre.get("confirmation_token")) and bool(pre.get("preview")),
                         "save_map_view: no preview or token")
                _require(not session.logged_in, "the preview should not log in or send anything")
                # The maps that exist before the save, so a failed confirm can find what it may have made.
                before = await run(c, "list_saved_maps", {})
                before_ids.update(m["id"] for m in before.get("maps", []) if isinstance(m.get("id"), int))
                save_sent = True
                res = await c.call_tool("save_map_view", {**args, "confirm": True,
                                                          "confirmation_token": pre["confirmation_token"]})
                saved = record(res)
                if res.is_error:  # the code is a fixed server code, never a value from the site
                    code = (saved.get("error") or {}).get("code")
                    _require(False, f"save_map_view failed ({code if isinstance(code, str) else 'no code'})")
                created_id, created_uuid = saved.get("id"), saved.get("uuid")
                _require(isinstance(created_id, int) and isinstance(created_uuid, str), "save_map_view: no id/uuid")
                _require(saved.get("share_url") == SHARE_PREFIX + created_uuid, "save_map_view: bad share link")
                _require((saved.get("untrusted_text") or {}).get("name") == MAP_NAME, "save_map_view: wrong name")
                _require(any(p.startswith(APPROVAL_PHRASE) for p in prompts), "no approval prompt for the save")
                remember_cookies()

                # 3. The share link is public: a separate anonymous server reads it.
                async with Client(anon_server) as anon:
                    view = await run(anon, "get_saved_map", {"uuid": created_uuid})
                _require((view.get("untrusted_text") or {}).get("name") == MAP_NAME, "get_saved_map: wrong name")
                _require([v.get("id") for v in view.get("visible_layers", [])] == [layer_id],
                         "get_saved_map: wrong visible layers")
                _require(view.get("zoom") == ZOOM, "get_saved_map: wrong zoom")

                # 4. The account's list shows it.
                maps = await run(c, "list_saved_maps", {})
                _require(any(m.get("uuid") == created_uuid and m.get("id") == created_id
                             for m in maps.get("maps", [])), "list_saved_maps: the new map is missing")

                # 5. delete_saved_map: preview, then confirm.
                gone = await delete_via_tool(c, created_id)
                _require(gone.get("deleted") is True and gone.get("id") == created_id, "delete_saved_map failed")
                _require(any(p.startswith(DELETE_PHRASE) for p in prompts), "no approval prompt for the delete")
                deleted = True

                # 6. Gone from the list and from the public by-uuid read.
                maps = await run(c, "list_saved_maps", {})
                _require(all(m.get("uuid") != created_uuid for m in maps.get("maps", [])),
                         "list_saved_maps: the deleted map is still listed")
                async with Client(anon_server) as anon:
                    await run(anon, "get_saved_map", {"uuid": created_uuid}, error="not_found")
                remember_cookies()
            except (Exception, pytest.fail.Exception) as exc:  # re-raised after the client has closed
                failure = exc
            finally:
                if save_sent and not isinstance(created_id, int):
                    # The save confirm failed after it was sent: the map may exist without a known id.
                    created_id = None
                    found = await find_left_over(c)
                    if found is None:
                        left_over_unknown = True
                    else:
                        left_over.extend(found)
                if created_id is not None and not deleted:
                    deleted = await cleanup_via_tool(c, created_id)
                for map_id in list(left_over):
                    if await cleanup_via_tool(c, map_id):  # refused for maps this process did not record
                        left_over.remove(map_id)
    finally:
        try:
            if session is not None:
                # Last resort: one direct DELETE per map through the session's single-send write path.
                pending = ([created_id] if created_id is not None and not deleted else []) + list(left_over)
                for map_id in pending:
                    try:
                        with write_permit():
                            resp = await session.send_write("DELETE", f"/projects/api/saved-maps/{map_id}")
                        gone = resp.status == 200
                    except EnviroDataError as err:
                        gone = err.code == "not_found"  # already gone
                    except Exception:  # noqa: BLE001 - reported with a fixed message below
                        gone = False
                    if map_id == created_id:
                        deleted = gone
                    cleanup_failed = cleanup_failed or not gone
        finally:
            try:
                if session is not None:
                    await session.aclose()  # POST /auth/logout, then the jar is cleared
                await anon_state.client.aclose()
                await state.client.aclose()
            finally:
                root.removeHandler(caplog.handler)

    _require(not cleanup_failed, f"cleanup failed: delete the saved map named {MAP_NAME!r} on the projects page")
    _require(not left_over_unknown, f"the save may have created a map that could not be found: check for and delete "
                                    f"the saved map named {MAP_NAME!r} on the projects page")
    if failure is not None:
        raise failure
    _require(not session.logged_in, "still logged in after shutdown")

    # PII scan of everything the run produced.
    captured = capfd.readouterr()
    for text, what in (("\n".join(results), "tool results"), (captured.err, "stderr"),
                       (caplog.text, "log records"), (captured.out, "stdout")):
        _scan(text, username=username, cookies=cookies, what=what)
    # Request hygiene: the only state-changing requests are login, logout and the two saved-map writes,
    # and no report, project or template endpoint was touched.
    logged = set(re.findall(r"\b(GET|POST|PATCH|DELETE|PUT) (/\S*)", caplog.text))
    writes = {(m, p) for m, p in logged if m != "GET"}
    _require(writes <= {("POST", "/auth/login"), ("POST", "/auth/logout"), ("POST", "/projects/api/saved-maps"),
                        ("DELETE", "/projects/api/saved-maps/{id}")}, "an unexpected state-changing request was logged")
    _require(("POST", "/projects/api/saved-maps") in writes and ("DELETE", "/projects/api/saved-maps/{id}") in writes,
             "the saved-map create or delete request was not logged")
    _require(not any("report" in p or p.startswith("/projects/{id}") for _, p in logged),
             "a report or project endpoint was requested")
