"""CatalogStore: metadata-only catalog, in memory by default (design §3.3).

- Built lazily on the first tool call that needs it (9 GETs, excluded from the per-call
  budget and reported as ``meta.catalog_requests``).
- Refreshed when older than 24 h, or when the ``main.css?v=`` token changed; the token is
  checked with ``GET /`` at most once an hour, only when a tool needs the catalog.
- A failed refresh keeps the stale catalog and adds a "catalog stale since ..." warning.
- ``ENVIRODATA_CATALOG_DISK_CACHE=1`` (opt-in) persists the metadata JSON with mode 0600.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..categories import category_mismatch
from ..client.budget import catalog_scope
from ..client.errors import EnviroDataError
from .builder import CATALOG_SCHEMA_VERSION, build_catalog_async, clean_link, parse_version_token

log = logging.getLogger("envirodata_mcp.catalog")

TTL_S = 24 * 3600.0
TOKEN_CHECK_S = 3600.0
# After a failed refresh, the stale catalog is served for this long before the next attempt.
REFRESH_RETRY_S = TOKEN_CHECK_S
DISK_CACHE_NAME = "catalog.json"

HIDDEN_NOTE = (
    "Hidden OGC table: not shown in the site's web map; exposed only because "
    "ENVIRODATA_ENABLE_HIDDEN_TABLES=1. No numeric id, title or description."
)


@dataclass
class LayerRecord:
    """A UI layer or an exposed hidden table."""

    id: int | None
    name: str
    title: str
    category: str | None
    group_path: list[str]
    group_ids: list[int]
    geometry_type: str | None
    geometry_class: str
    geometry_class_source: str
    srid: int | None
    unique_column: str | None
    downloadable: bool
    description_text: str
    source_links: list[str]
    style: Any
    starting_opacity: float | None
    volatile: bool
    cadence_note: str | None
    inferred_agency: list[str]
    personal_data_note: str | None
    hidden: bool
    queryable: bool = True

    @classmethod
    def from_ui(cls, d: dict[str, Any]) -> LayerRecord:
        return cls(
            id=d["id"], name=d["name"], title=d.get("title") or d["name"], category=d.get("category"),
            group_path=list(d.get("group_path") or []), group_ids=list(d.get("group_ids") or []),
            geometry_type=d.get("geometry_type"), geometry_class=d.get("geometry_class") or "unknown",
            geometry_class_source=d.get("geometry_class_source") or "catalog", srid=d.get("srid"),
            unique_column=d.get("unique_column"), downloadable=bool(d.get("downloadable")),
            description_text=d.get("description_text") or "",
            # Links are cleaned at build time; cleaned again here for catalogs from the disk cache.
            source_links=[c for u in d.get("source_links") or [] if isinstance(u, str) and (c := clean_link(u))],
            style=d.get("style"), starting_opacity=d.get("starting_opacity"), volatile=bool(d.get("volatile")),
            cadence_note=d.get("cadence_note"), inferred_agency=list(d.get("inferred_agency") or []),
            personal_data_note=d.get("personal_data_note"), hidden=False,
        )

    @classmethod
    def from_hidden(cls, d: dict[str, Any]) -> LayerRecord:
        return cls(
            id=None, name=d["name"], title=d["name"], category=None, group_path=[], group_ids=[],
            geometry_type=d.get("geometry_type"), geometry_class=d.get("geometry_class") or "unknown",
            geometry_class_source="catalog", srid=d.get("srid"), unique_column=d.get("unique_column"),
            downloadable=False, description_text="", source_links=[], style=None, starting_opacity=None,
            volatile=False, cadence_note=None, inferred_agency=[],
            personal_data_note=d.get("personal_data_note"), hidden=True,
            # Verified queryable on 2026-12-02 (eval addendum #9); exposure still needs the flag.
            queryable=True,
        )


@dataclass
class Catalog:
    data: dict[str, Any]
    fetched_at: float  # epoch seconds (local clock)
    hidden_enabled: bool
    layers: list[LayerRecord] = field(default_factory=list)
    by_id: dict[int, LayerRecord] = field(default_factory=dict)
    by_name: dict[str, LayerRecord] = field(default_factory=dict)
    by_title: dict[str, list[LayerRecord]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for d in self.data.get("layers", []):
            rec = LayerRecord.from_ui(d)
            self.layers.append(rec)
            self.by_id[rec.id] = rec  # type: ignore[index]
            self.by_name[rec.name] = rec
            self.by_title.setdefault(rec.title.lower(), []).append(rec)
        if self.hidden_enabled:
            for d in self.data.get("hidden_tables", []):
                if d.get("never_exposed") or not d.get("has_geometry"):
                    continue
                rec = LayerRecord.from_hidden(d)
                self.layers.append(rec)
                self.by_name[rec.name] = rec

    @property
    def version(self) -> str | None:
        return self.data.get("version_token")

    @property
    def fetched_at_iso(self) -> str:
        return self.data.get("fetched_at") or ""

    @property
    def groups(self) -> list[dict[str, Any]]:
        return list(self.data.get("groups", []))

    def known_table(self, name: str) -> bool:
        return name in self.by_name

    def resolve(self, ref: int | str) -> LayerRecord:
        """Resolve a LayerRef: numeric id, table name, or exact title (case-insensitive)."""
        if isinstance(ref, bool):
            raise EnviroDataError("invalid_input", "layer must be a numeric id, a table name or a title")
        if isinstance(ref, int):
            rec = self.by_id.get(ref)
            if rec is None:
                raise EnviroDataError("not_found", f"no layer with id {ref}",
                                      hint="use search_layers to find layer ids")
            return rec
        s = str(ref).strip()
        if s.isdigit():
            return self.resolve(int(s))
        if s in self.by_name:
            return self.by_name[s]
        titles = self.by_title.get(s.lower())
        if titles:
            if len(titles) > 1:
                raise EnviroDataError(
                    "invalid_input", "that title matches several layers; use the numeric id",
                    details={"candidates": [t.id for t in titles][:10]},
                )
            return titles[0]
        raise EnviroDataError("not_found", "no layer with that id, table name or title",
                              hint="use search_layers to find layers")


class CatalogStore:
    def __init__(
        self,
        client: Any,
        *,
        hidden_enabled: bool = False,
        disk_cache: bool = False,
        cache_dir: Path | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._client = client
        self._hidden = hidden_enabled
        self._disk = disk_cache
        self._cache_dir = cache_dir
        self._clock = clock
        self._lock = asyncio.Lock()
        self._catalog: Catalog | None = None
        self._last_token_check = 0.0
        self._last_failed_refresh: float | None = None
        self._stale_since: str | None = None
        self.build_warnings: list[str] = []
        self.category_warnings: list[str] = []
        if self._disk:
            self._load_disk()

    @property
    def current(self) -> Catalog | None:
        return self._catalog

    async def _fetch(self, progress: Callable[[int, int, str], Awaitable[None]] | None) -> dict[str, Any]:
        with catalog_scope():
            res = await build_catalog_async(
                self._client.get_text, self._client.get_json, progress=progress
            )
        for w in res.warnings:
            log.warning("catalog: %s", w)
        self.build_warnings = res.warnings
        return res.catalog

    def _install(self, data: dict[str, Any]) -> None:
        now = self._clock()
        self._catalog = Catalog(data=data, fetched_at=now, hidden_enabled=self._hidden)
        self._last_token_check = now
        self._last_failed_refresh = None
        self._stale_since = None
        self._check_categories()
        if self._disk:
            self._save_disk(data)

    def _check_categories(self) -> None:
        cat = self._catalog
        roots = [g.get("name") for g in (cat.data.get("root_groups") or []) if isinstance(g, dict)] if cat else []
        self.category_warnings = category_mismatch(roots)
        if self.category_warnings:
            log.warning("catalog: the site's root categories differ from the static category list")

    async def get(
        self,
        *,
        warnings: list[str] | None = None,
        progress: Callable[[int, int, str], Awaitable[None]] | None = None,
    ) -> Catalog:
        async with self._lock:
            now = self._clock()
            cat = self._catalog
            if cat is None:
                self._install(await self._fetch(progress))
                assert self._catalog is not None
                return self._catalog
            need_refresh = now - cat.fetched_at >= TTL_S
            if (
                need_refresh
                and self._last_failed_refresh is not None
                and now - self._last_failed_refresh < REFRESH_RETRY_S
            ):
                # A refresh failed recently: serve the stale catalog without retrying yet.
                self._mark_stale(warnings)
                return cat
            if not need_refresh and now - self._last_token_check >= TOKEN_CHECK_S:
                try:
                    with catalog_scope():
                        home = await self._client.get_text("/", None)
                    self._last_token_check = now
                    token = parse_version_token(home)
                    if token and token != cat.version:
                        need_refresh = True
                except EnviroDataError:
                    self._last_token_check = now
                    self._mark_stale(warnings)
                    return cat
            if need_refresh:
                try:
                    self._install(await self._fetch(progress))
                except EnviroDataError:
                    self._last_failed_refresh = now
                    self._mark_stale(warnings)
                    return cat
            elif self._stale_since and warnings is not None:
                warnings.append(f"catalog stale since {self._stale_since}")
            assert self._catalog is not None
            return self._catalog

    def _mark_stale(self, warnings: list[str] | None) -> None:
        cat = self._catalog
        if self._stale_since is None and cat is not None:
            self._stale_since = cat.fetched_at_iso or datetime.fromtimestamp(cat.fetched_at, UTC).isoformat()
        if warnings is not None:
            warnings.append(f"catalog stale since {self._stale_since}; refresh failed, using cached metadata")

    # ---- optional disk cache (opt-in) ------------------------------------------------
    def _disk_path(self) -> Path | None:
        return self._cache_dir / DISK_CACHE_NAME if self._cache_dir else None

    def _save_disk(self, data: dict[str, Any]) -> None:
        path = self._disk_path()
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            tmp = path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"saved_at": self._clock(), "catalog": data}, fh)
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except OSError:
            log.warning("catalog: could not write the disk cache")

    def _load_disk(self) -> None:
        path = self._disk_path()
        if path is None or not path.exists():
            return
        try:
            with open(path, encoding="utf-8") as fh:
                blob = json.load(fh)
            saved = float(blob["saved_at"])
            data = blob["catalog"]
            if data.get("schema_version") != CATALOG_SCHEMA_VERSION or self._clock() - saved >= TTL_S:
                return
            self._catalog = Catalog(data=data, fetched_at=saved, hidden_enabled=self._hidden)
            self._last_token_check = 0.0
            self._check_categories()
        except (OSError, ValueError, KeyError, TypeError):
            log.warning("catalog: disk cache unreadable; ignoring it")
