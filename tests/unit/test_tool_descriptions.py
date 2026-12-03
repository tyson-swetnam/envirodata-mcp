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
