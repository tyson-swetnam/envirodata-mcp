"""M3 exit criterion (design §12): with the write flags off, the tool list is identical to M2.

``M2_TOOLS`` pins a SHA-256 of every M2 tool as the client sees it (name, description, input and
output schema, annotations), taken from the M2 code (commit bb3a0eb) before any M3 change. The only
deliberate changes are two static texts that said generate_report was "not available in this version"
(the list_report_templates note and whoami's ``tiers.writes`` field description); they were reworded to
be true whether or not writes are on, and their hashes were re-pinned. Otherwise there are no
exceptions: ``get_saved_map`` keeps the M2 free string map for ``untrusted_text`` even though by-uuid is
now observed to return ``{name, state}`` (eval-auth §10), because the runtime output was already ``{name}``.
"""

from __future__ import annotations

import hashlib
import json

import pytest
from mcp import Client

from envirodata_mcp.client.session import ACCOUNT_TIERS, WRITE_TIERS
from envirodata_mcp.client.throttle import NullThrottle
from envirodata_mcp.config import load_settings
from envirodata_mcp.server import build_server, build_state
from envirodata_mcp.tools.whoami import NOTE_WRITES_ON

M2_PUBLIC = ("search_layers", "get_layer_info", "query_features", "get_field_values", "identify_point",
             "summarize_area", "geocode_place", "download_layer", "get_saved_map", "render_map", "whoami")
M2_ACCOUNT = ("list_projects", "get_project", "download_project_file", "list_report_templates", "list_saved_maps")
M2_TOOLS = {
    "search_layers": "64cd24f3ad7c57252ba454f914e759200dafaacf0e7fa14315e0896344f36ddc",
    "get_layer_info": "6e73e86ef6f32012c4f2f7c8d952591b701168f0cea97749052000ab627f131a",
    "query_features": "51a244146ce8994c3ce9e84473f593a163e63b0325895d277292282c4a008701",
    "get_field_values": "fee3676b6381cb2f0bda05e2c1f3ecc65001c0265deae290c07e7eec8293f6b4",
    "identify_point": "b0cf2aeb0b5eda8eb4c7a00800ccadd7b5d9015a0f0d6b06c00b52ed356199f3",
    "summarize_area": "849fc971b57be90bbf7421b0e7d19c91de2b10b125b0ffeadcb0a217c6837e71",
    "geocode_place": "5745c35e2ba127b4252477dedc7ea0ce5939d1de4e1d77bece446d3c5ca939d8",
    "download_layer": "d69b62ae6d2f69d4b79dafbd5f326b98838d1180541018a10644dbc7cbf8ea71",
    "get_saved_map": "6f27d514612b6fd2d852b0239d8f9b5ceac9f8008f13068dc5ab7276e4243778",
    "render_map": "27967770046196718a332298b738594fe2200e1090a48ed815fc769de9c2bb6f",
    "whoami": "035d483a4b5608a79d31a2bbd8ebc192924dd8ec4e17264b584f695d28026909",
    "list_projects": "c5dd7fd41efc0c6b88c6f7981075bb90fed4bdf162d9fe26f82d776e79f61f93",
    "get_project": "6c2248dd89f155a14c9b71c95131faad517348779b09b50b6e6d2d8815934079",
    "download_project_file": "20710460fe67a8de518eb2707311c28329adde0ccdb63a46203d4eb90cd0ce39",
    "list_report_templates": "1c5feb35e700d93f97979a08f9d1f5b7715d1c7337342ae9df494510c3b78f64",
    "list_saved_maps": "50bcb8e82531acaa0db0fe9c66c689998274dcbb06962148cd99848df429d5a5",
}
CREDS = {"ENVIRODATA_USERNAME": "fake-user", "ENVIRODATA_PASSWORD": "fake-pass"}


def _digest(tool: dict) -> str:
    return hashlib.sha256(json.dumps(tool, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                          .encode("utf-8")).hexdigest()


async def _tools(env: dict[str, str]) -> list[dict]:
    s = load_settings(env)
    server = build_server(s, state=build_state(s, throttle=NullThrottle()))
    async with Client(server) as c:
        return [t.model_dump(mode="json", by_alias=True, exclude_none=True) for t in (await c.list_tools()).tools]


@pytest.mark.parametrize(("extra", "names"), [
    ({}, M2_PUBLIC),
    (CREDS, M2_PUBLIC + M2_ACCOUNT),
    # The write flag alone (no account), or in testing mode, registers nothing new.
    ({"ENVIRODATA_ENABLE_WRITES": "1"}, M2_PUBLIC),
    ({"ENVIRODATA_ENABLE_WRITES": "1", "ENVIRODATA_TESTING": "1"}, M2_PUBLIC),
    # Tier-B and delete flags never register anything on their own.
    ({**CREDS, "ENVIRODATA_ENABLE_PROJECT_WRITES": "1", "ENVIRODATA_ALLOW_DELETE_ANY_SAVED_MAP": "1",
      "ENVIRODATA_ALLOW_UNELICITED_PROJECT_WRITES": "1"}, M2_PUBLIC + M2_ACCOUNT),
])
async def test_flags_off_tool_list_is_identical_to_m2(env, router, extra, names):
    tools = await _tools({**env, **extra})
    assert [t["name"] for t in tools] == list(names)
    for t in tools:
        assert _digest(t) == M2_TOOLS[t["name"]], t["name"]


async def test_m2_tools_keep_their_schemas_when_writes_are_on(env, router):
    """§2.4: a tool's schema never changes with configuration; the write flag only adds tools."""
    tools = {t["name"]: t for t in await _tools({**env, **CREDS, "ENVIRODATA_ENABLE_WRITES": "1"})}
    for name in M2_PUBLIC + M2_ACCOUNT:
        assert _digest(tools[name]) == M2_TOOLS[name], name
    assert not {"create_project", "revise_project_aoi", "attach_report_to_project"} & set(tools)


async def test_get_saved_map_output_schema_is_the_m2_one(env, router):
    """by-uuid is observed to return {name, state}; the output keeps M2's free string map for the name."""
    (tool,) = [t for t in await _tools(env) if t["name"] == "get_saved_map"]
    schema = tool["outputSchema"]
    assert sorted(schema["properties"]) == ["absence_note", "basemap", "caveat", "center", "hidden_layer_count",
                                            "meta", "share_url", "truncated", "untrusted_text", "uuid",
                                            "visible_layers", "zoom"]
    assert schema["properties"]["untrusted_text"] == {
        "anyOf": [{"additionalProperties": {"type": "string"}, "type": "object"}, {"type": "null"}],
        "default": None, "title": "Untrusted Text"}


def test_writes_tier_follows_the_flag_and_the_account(env):
    for extra, tiers in [
        ({}, None),
        (CREDS, ACCOUNT_TIERS),
        ({**CREDS, "ENVIRODATA_ENABLE_WRITES": "1"}, WRITE_TIERS),
        ({**CREDS, "ENVIRODATA_ENABLE_WRITES": "0"}, ACCOUNT_TIERS),
        ({"ENVIRODATA_ENABLE_WRITES": "1"}, None),
    ]:
        st = build_state(load_settings({**env, **extra}), throttle=NullThrottle())
        assert st.client.enabled_tiers == frozenset({"public"})  # the anonymous client never changes
        if tiers is None:
            assert st.session is None and not st.writes_enabled
        else:
            assert st.session is not None and st.session.client.enabled_tiers == tiers
            assert st.writes_enabled == ("writes" in tiers)


async def test_writes_on_texts_do_not_leave_generate_report_unavailable(env, router):
    """The list_report_templates note and whoami's tiers.writes description are worded so they are true
    whether or not the write tools are registered (changed deliberately in M3; hashes updated above)."""
    tools = {t["name"]: t for t in await _tools({**env, **CREDS, "ENVIRODATA_ENABLE_WRITES": "1"})}
    note = "generate_report is available only when write tools are enabled"
    assert note in tools["list_report_templates"]["description"]
    assert "When this tool is listed it is available" in tools["generate_report"]["description"]
    assert "generate_report" in NOTE_WRITES_ON and "tiers.writes is true" in NOTE_WRITES_ON
