"""Tool descriptions match docs/mcp-design.md §9.1 verbatim (plus a short static note)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from mcp import Client

from envirodata_mcp.server import DESC, EXTRA_NOTES, PUBLIC_TOOL_NAMES, SPEC_DESC, build_server

DESIGN = Path(__file__).resolve().parents[2] / "docs" / "mcp-design.md"


def _spec_descriptions() -> dict[str, str]:
    doc = DESIGN.read_text(encoding="utf-8")
    out: dict[str, str] = {}
    pattern = r'^#### `(\w+)`.*?\n(?:.*\n)*?- \*\*Description[^:]*:\*\* "(.*)"\s*$'
    for m in re.finditer(pattern, doc, re.M):
        out.setdefault(m.group(1), m.group(2))
    return out


@pytest.mark.parametrize("name", PUBLIC_TOOL_NAMES)
def test_spec_text_is_verbatim(name):
    spec = _spec_descriptions()
    assert SPEC_DESC[name] == spec[name]
    assert DESC[name].startswith(spec[name])
    extra = DESC[name][len(spec[name]):].strip()
    assert extra == EXTRA_NOTES.get(name, "")


async def test_server_exposes_pinned_descriptions(settings):
    server = build_server(settings)
    async with Client(server) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
    assert {n: tools[n].description for n in PUBLIC_TOOL_NAMES} == {n: DESC[n] for n in PUBLIC_TOOL_NAMES}


def test_notes_no_longer_limit_aois():
    """M1b: multi-part and file AOIs are available, so no note says the AOI must be one polygon."""
    for name, note in EXTRA_NOTES.items():
        assert "one polygon" not in note and "multi-part" not in note, name
    assert "summarize_area" not in EXTRA_NOTES


async def test_query_features_schema_has_cursor(settings):
    server = build_server(settings)
    async with Client(server) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
    props = tools["query_features"].input_schema["properties"]
    assert "cursor" in props and props["cursor"].get("anyOf")
    assert "next_cursor" in tools["query_features"].output_schema["properties"]
    # offset is the paging method without an AOI too: the text must not suggest it needs one
    off = props["offset"]["description"]
    assert "next_offset" in off and "single-part AOIs only" not in off


async def test_query_features_geometry_available(settings):
    """M1b: geometry summary/full are available, so the M1a "geometry=none only" note is gone."""
    assert "query_features" not in EXTRA_NOTES
    assert DESC["query_features"] == SPEC_DESC["query_features"]
    server = build_server(settings)
    async with Client(server) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
    qf = tools["query_features"]
    geom = qf.input_schema["properties"]["geometry"]
    assert geom["enum"] == ["none", "summary", "full"] and "only" not in geom["description"]
    assert "100" in qf.input_schema["properties"]["limit"]["description"]
    out = qf.output_schema["properties"]
    assert {"features", "geometry_mode", "geometry_info", "rows"} <= set(out)


async def test_download_layer_save_mode_available(settings):
    """M1b: save mode is implemented, so no note says it arrives later; the schema covers both modes."""
    note = EXTRA_NOTES["download_layer"]
    assert "later" not in note and "save" in note and "explicitly" in note
    for name, text in EXTRA_NOTES.items():
        assert "arrives later" not in text and "M1b" not in text, name
    server = build_server(settings)
    async with Client(server) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
    dl = tools["download_layer"]
    props = dl.input_schema["properties"]
    assert props["mode"]["enum"] == ["link", "save"] and props["mode"]["default"] == "link"
    assert "ENVIRODATA_MAX_DOWNLOAD_MB" in props["max_mb"]["description"]
    out = dl.output_schema["properties"]
    assert {"url", "path", "bytes", "sha256", "content_type", "provenance_sidecar", "caveat", "meta"} <= set(out)
    assert set(dl.output_schema.get("required", [])) <= {"layer", "format", "mode", "note", "meta"}


async def test_annotations_download_layer_is_not_read_only(settings):
    # Save mode writes a local file, so clients that honour annotations should ask first.
    server = build_server(settings)
    async with Client(server) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
    dl = tools["download_layer"].annotations
    assert dl.read_only_hint is False and dl.destructive_hint is False and dl.idempotent_hint is False
    assert dl.open_world_hint is True
    for name in PUBLIC_TOOL_NAMES:
        if name != "download_layer":
            assert tools[name].annotations.read_only_hint is True, name


# ---- M3 tier-A write tools (design §9.3) -----------------------------------------------------------------
WRITE_TOOLS = ("generate_report", "get_report_job", "save_map_view", "delete_saved_map", "update_project_metadata")
CONFIRMING = ("generate_report", "save_map_view", "delete_saved_map", "update_project_metadata")


@pytest.mark.parametrize("name", WRITE_TOOLS)
def test_write_tool_spec_text_is_verbatim(name):
    from envirodata_mcp.server import PREVIEW_SENTENCE, WRITE_TOOL_NAMES

    assert set(WRITE_TOOLS) == set(WRITE_TOOL_NAMES)
    spec = _spec_descriptions()[name].replace("[preview sentence]", PREVIEW_SENTENCE)
    assert SPEC_DESC[name] == spec
    assert DESC[name] == spec + " " + EXTRA_NOTES[name]
    # §9.3: every confirming tool's description is self-contained and includes the preview sentence.
    assert (PREVIEW_SENTENCE in DESC[name]) == (name in CONFIRMING)


def test_preview_sentence_matches_the_design():
    from envirodata_mcp.server import PREVIEW_SENTENCE

    doc = DESIGN.read_text(encoding="utf-8")
    assert f'*"{PREVIEW_SENTENCE}"*' in doc


def test_experimental_tools_say_so():
    for name in ("generate_report", "get_report_job", "update_project_metadata"):
        assert "Experimental" in EXTRA_NOTES[name], name


async def test_write_tools_expose_pinned_descriptions_and_annotations(env, router):
    from envirodata_mcp.client.throttle import NullThrottle
    from envirodata_mcp.config import load_settings
    from envirodata_mcp.server import build_state

    s = load_settings({**env, "ENVIRODATA_USERNAME": "fake-user", "ENVIRODATA_PASSWORD": "fake-pass",
                       "ENVIRODATA_ENABLE_WRITES": "1"})
    server = build_server(s, state=build_state(s, throttle=NullThrottle()))
    async with Client(server) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
    assert {n: tools[n].description for n in WRITE_TOOLS} == {n: DESC[n] for n in WRITE_TOOLS}
    for name in WRITE_TOOLS:
        a = tools[name].annotations
        assert a.read_only_hint is False and a.open_world_hint is True, name
        props = tools[name].input_schema["properties"]
        assert ("confirm" in props and "confirmation_token" in props) == (name in CONFIRMING), name
    d = tools["delete_saved_map"].annotations
    assert d.destructive_hint is True and d.idempotent_hint is True
    # §2.5: destructiveHint=true on irreversible tools; generate_report's job cannot be deleted (§7.1).
    g = tools["generate_report"].annotations
    assert g.destructive_hint is True and g.idempotent_hint is False
    for name in ("save_map_view", "update_project_metadata", "get_report_job"):
        a = tools[name].annotations
        assert a.idempotent_hint is False and a.destructive_hint is False, name
    # §9.3 inputs.
    gr = tools["generate_report"].input_schema["properties"]
    assert gr["wait_s"]["default"] == 300 and gr["wait_s"]["maximum"] == 900 and gr["download"]["default"] is True
    assert tools["get_report_job"].input_schema["properties"]["wait_s"]["default"] == 0
    sm = tools["save_map_view"].input_schema["properties"]
    assert sm["basemap"]["enum"] == ["topo", "satellite", "terrain", "streets", "lightgray", "natgeo", "osm"]
    assert sm["basemap"]["default"] == "topo"
