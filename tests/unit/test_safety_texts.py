"""Fixed safety texts match design §2.1/§2.7 verbatim; envelope and main entry point."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from envirodata_mcp.safety.disclaimer import ABSENCE_NOTE, CAVEAT, DISCLAIMER, SERVER_INSTRUCTIONS

DESIGN = Path(__file__).resolve().parents[2] / "docs" / "mcp-design.md"


def _quote_after(text: str, marker: str) -> str:
    idx = text.index(marker)
    m = re.search(r"^> (.+)$", text[idx:], re.M)
    assert m
    return m.group(1).strip()


@pytest.mark.skipif(not DESIGN.exists(), reason="design doc not present")
def test_texts_verbatim_from_design():
    doc = DESIGN.read_text(encoding="utf-8")
    assert _quote_after(doc, "**Caveat.**") == CAVEAT
    assert _quote_after(doc, "**Absence note.**") == ABSENCE_NOTE
    assert _quote_after(doc, "**Disclaimer.**") == DISCLAIMER
    assert _quote_after(doc, "### 2.7 Server instructions") == SERVER_INSTRUCTIONS
    assert len(CAVEAT) < 200


def test_main_reports_to_stderr_and_refuses_bad_config(monkeypatch, capsys, tmp_path):
    from envirodata_mcp import __main__ as entry

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ENVIRODATA_CACHE_DIR", str(tmp_path / "c"))
    monkeypatch.setenv("ENVIRODATA_TESTING", "1")
    monkeypatch.setenv("ENVIRODATA_BASE_URL", "http://not-https.example.invalid")
    assert entry.main() == 2
    assert "configuration error" in capsys.readouterr().err

    monkeypatch.delenv("ENVIRODATA_BASE_URL")
    ran = {}

    class FakeServer:
        def run(self, transport):
            ran["transport"] = transport

    import envirodata_mcp.server as server_mod

    monkeypatch.setattr(server_mod, "build_server", lambda settings: FakeServer())
    assert entry.main() == 0
    captured = capsys.readouterr()
    assert ran["transport"] == "stdio"
    assert "envirodata-mcp startup" in captured.err and captured.out == ""
