"""scripts/build_catalog.py stays a thin, CLI-compatible wrapper over the package builder."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from tests.conftest import fixture_text

ROOT = Path(__file__).resolve().parents[2]


def _load():
    spec = importlib.util.spec_from_file_location("build_catalog_script", ROOT / "scripts" / "build_catalog.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_script_uses_package_builder_and_keeps_output_keys(tmp_path, monkeypatch):
    mod = _load()
    pages = {
        "/": fixture_text("home.html"),
        "/explore/": fixture_text("explore.html"),
        "/ogc/layers": fixture_text("ogc_layers.json"),
    }
    calls = []

    def fake_get(path, params=None):
        calls.append((path, params))
        if path == "/data/x":
            return fixture_text(f"data_x_{params['group_id']}.html")
        return pages[path]

    monkeypatch.setattr(mod, "get", fake_get)
    out = tmp_path / "layers.json"
    assert mod.main(["-o", str(out)]) == 0
    data = json.loads(out.read_text())
    for key in ("source", "note", "counts", "root_groups", "groups", "hidden_ogc_tables", "download_blocked_ids",
                "layers"):
        assert key in data
    layer_keys = {"id", "name", "title", "wms_path", "type", "starting_opacity", "group_ids", "group_path",
                  "category", "geometry_type", "srid", "unique_column", "in_ogc_catalog", "downloadable",
                  "description_text", "source_links", "style"}
    assert layer_keys <= set(data["layers"][0])
    assert data["version_token"] == "1700000001"
    assert [c[0] for c in calls] == ["/", "/explore/", "/ogc/layers", "/data/x", "/data/x"]
    # --explore-html skips fetching /explore/
    saved = tmp_path / "explore.html"
    saved.write_text(fixture_text("explore.html"))
    calls.clear()
    assert mod.main(["-o", str(out), "--explore-html", str(saved)]) == 0
    assert "/explore/" not in [c[0] for c in calls]
