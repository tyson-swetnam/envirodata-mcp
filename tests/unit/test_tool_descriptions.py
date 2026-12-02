"""Tool descriptions match docs/mcp-design.md §9.1 verbatim (plus a short M1a note)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from mcp import Client

from envirodata_mcp.server import DESC, M1A_NOTES, PUBLIC_TOOL_NAMES, SPEC_DESC, build_server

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
    assert extra == M1A_NOTES.get(name, "")


async def test_server_exposes_pinned_descriptions(settings):
    server = build_server(settings)
    async with Client(server) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
    assert {n: tools[n].description for n in PUBLIC_TOOL_NAMES} == {n: DESC[n] for n in PUBLIC_TOOL_NAMES}
