"""Shared test fixtures. Unit tests never touch the network (a guard fixture enforces it)."""

from __future__ import annotations

import json
import socket
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from envirodata_mcp import PRODUCTION_ORIGIN
from envirodata_mcp.client.throttle import NullThrottle
from envirodata_mcp.config import load_settings
from envirodata_mcp.server import build_state

FIXTURES = Path(__file__).parent / "fixtures" / "synthetic"
ORIGIN = PRODUCTION_ORIGIN


class NetworkBlocked(RuntimeError):
    pass


@pytest.fixture(autouse=True)
def _block_network(request, monkeypatch):
    """Fail any test that tries real network I/O (live tests are exempt)."""
    if request.node.get_closest_marker("live"):
        yield
        return

    def guard(*a: Any, **k: Any) -> Any:
        raise NetworkBlocked("real network access is blocked in unit tests")

    monkeypatch.setattr(socket, "create_connection", guard)
    monkeypatch.setattr(socket, "getaddrinfo", guard)
    monkeypatch.setattr(socket.socket, "connect", guard)
    monkeypatch.setattr(socket.socket, "connect_ex", guard)
    yield


def fixture_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def fixture_json(name: str) -> Any:
    return json.loads(fixture_text(name))


@pytest.fixture
def env(tmp_path) -> dict[str, str]:
    # Every directory the server may write to is inside tmp_path (Path.home() ignores this dict).
    return {"HOME": str(tmp_path / "home"), "ENVIRODATA_CACHE_DIR": str(tmp_path / "cache"),
            "ENVIRODATA_DOWNLOAD_DIR": str(tmp_path / "downloads")}


@pytest.fixture
def settings(env):
    return load_settings(env)


async def _no_sleep(_s: float) -> None:
    return None


def mock_catalog_routes(router: respx.MockRouter) -> dict[str, respx.Route]:
    routes = {
        "home": router.get(f"{ORIGIN}/").mock(
            return_value=httpx.Response(200, text=fixture_text("home.html"), headers={"content-type": "text/html"})
        ),
        "explore": router.get(f"{ORIGIN}/explore/").mock(
            return_value=httpx.Response(200, text=fixture_text("explore.html"),
                                        headers={"content-type": "text/html"})
        ),
        "ogc": router.get(f"{ORIGIN}/ogc/layers").mock(
            return_value=httpx.Response(200, json=fixture_json("ogc_layers.json"))
        ),
        "x11": router.get(f"{ORIGIN}/data/x", params={"group_id": "11"}).mock(
            return_value=httpx.Response(200, text=fixture_text("data_x_11.html"),
                                        headers={"content-type": "text/html"})
        ),
        "x35": router.get(f"{ORIGIN}/data/x", params={"group_id": "35"}).mock(
            return_value=httpx.Response(200, text=fixture_text("data_x_35.html"),
                                        headers={"content-type": "text/html"})
        ),
    }
    return routes


@pytest.fixture
def router():
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as r:
        yield r


@pytest.fixture
def state(settings, router):
    mock_catalog_routes(router)
    return build_state(settings, throttle=NullThrottle(), sleep=_no_sleep)


def make_state(settings, router, **kw):
    mock_catalog_routes(router)
    return build_state(settings, throttle=NullThrottle(), sleep=_no_sleep, **kw)


def attr_payload(rows: list[dict[str, Any]], *, total: int | None = None, order_by=None, order_dir="asc",
                 columns=None, display=None, aliases=None) -> dict[str, Any]:
    """A synthetic /ogc/attributes response in the verified shape (eval addendum #10)."""
    columns = columns or ["id", "site_name", "county", "kind", "value_num", "mvt_id"]
    display = display or ["id", "Site Name", "County", "Kind", "Value", "mvt_id"]
    aliases = aliases or {"site_name": "Site Name", "county": "County", "kind": "Kind", "value_num": "Value",
                          "geometry": "geometry", "id": "edb_id"}
    return {
        "synthetic": True,
        "columns": columns,
        "display_columns": display,
        "column_aliases": aliases,
        "features": [{"properties": r} for r in rows],
        "total_count": len(rows) if total is None else total,
        "returned_count": len(rows),
        "limit": 25,
        "offset": 0,
        "order_by": order_by,
        "order_dir": order_dir,
    }


def row(i: int, county: str = "Testa", **extra: Any) -> dict[str, Any]:
    r = {"id": i, "Site Name": f"Fake Site {i}", "County": county, "Kind": "A", "Value": i * 1.5, "mvt_id": i}
    r.update(extra)
    return r
