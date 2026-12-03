"""Fixture hygiene (design §11.4): committed fixtures are synthetic and carry no PII or cookies."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures"
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
MAX_BYTES = 20 * 1024


def _tracked() -> list[str] | None:
    try:
        out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True,
                             timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.splitlines()


def _fixture_files() -> list[Path]:
    return [p for p in FIXTURES.rglob("*") if p.is_file()]


def test_every_fixture_is_labelled_synthetic():
    for p in _fixture_files():
        if "recorded" in p.parts:
            continue
        assert '"synthetic": true' in p.read_text(encoding="utf-8", errors="replace"), p


def test_no_recorded_fixtures_tracked_and_no_captures():
    tracked = _tracked()
    if tracked is None:
        pytest.skip("not a git checkout")
    assert not [t for t in tracked if t.startswith("tests/fixtures/recorded/")]
    capture_names = ("log.json", "cookies.txt")
    assert not [t for t in tracked if os.path.basename(t) in capture_names or t.endswith(".cookiejar")]
    assert not [t for t in tracked if os.path.basename(t).endswith(".env")]
    # Site content written by NHNM stays out of git (design §11.3); regenerate it with scripts/build_catalog.py.
    assert "docs/catalog/layers.json" not in tracked


def test_fixtures_have_no_pii_cookies_or_large_files():
    user = os.environ.get("ENVIRODATA_USERNAME")
    for p in _fixture_files():
        if "recorded" in p.parts:
            continue
        text = p.read_text(encoding="utf-8", errors="replace")
        assert p.stat().st_size <= MAX_BYTES, p
        for m in EMAIL.findall(text):
            assert m.endswith("@example.invalid"), (p, m)
        for needle in ("session=", "Set-Cookie", "Cookie:"):
            assert needle not in text, (p, needle)
        if user:
            assert user not in text, p
