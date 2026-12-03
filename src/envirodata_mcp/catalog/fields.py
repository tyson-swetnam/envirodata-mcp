"""Per-layer field metadata (design §3.3, verified shapes in eval addendum #10).

``GET /ogc/attributes/{table}?limit=1`` gives ``columns`` (raw names), ``display_columns``
(a list parallel to ``columns``; rows are keyed by these), ``column_aliases`` (a dict raw ->
alias that also contains the quirks ``"geometry":"geometry"`` and ``"id":"edb_id"``, which are
ignored) and ``total_count``. The returned row is discarded. Results are held in memory 24 h.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..client.errors import EnviroDataError
from ..safety.sanitize import CAP_NAME, sanitize_text

TTL_S = 24 * 3600.0
INTERNAL_COLUMNS = frozenset({"mvt_id"})
ALIAS_QUIRKS = {("geometry", "geometry"), ("id", "edb_id")}
DEFAULT_COLUMN_COUNT = 15


@dataclass
class FieldInfo:
    table: str
    columns: list[str]  # raw names, de-duplicated, in server order
    display: dict[str, str]  # raw -> display key used in rows
    total_count: int | None
    one_to_one: bool
    collision_warning: str | None = None
    display_subset: bool = False
    subset_columns: list[str] = field(default_factory=list)  # raw names of a real display subset
    fetched_at: float = 0.0
    _by_display: dict[str, str] = field(default_factory=dict)
    _by_lower: dict[str, list[str]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self._by_display = {}
        for raw in self.columns:
            disp = self.display.get(raw, raw)
            self._by_display.setdefault(disp, raw)
        self._by_lower = {}
        for raw in self.columns:
            self._by_lower.setdefault(raw.lower(), []).append(raw)
            disp = self.display.get(raw, raw)
            if disp.lower() != raw.lower():
                self._by_lower.setdefault(disp.lower(), []).append(raw)

    def alias(self, raw: str) -> str | None:
        disp = self.display.get(raw)
        return disp if disp and disp != raw else None

    def resolve(self, name: str) -> str | None:
        """Raw column for a raw name or display alias (exact first, then unique case-insensitive)."""
        if name in self.columns:
            return name
        if name in self._by_display:
            return self._by_display[name]
        cands = sorted(set(self._by_lower.get(name.lower(), [])))
        return cands[0] if len(cands) == 1 else None

    def valid_names(self, limit: int = 20) -> list[str]:
        return [c for c in self.columns if c not in INTERNAL_COLUMNS][:limit]

    def default_columns(self) -> list[str]:
        """Design §9.1: the layer's ``display_columns`` when the site sends a real subset,
        otherwise the first 15 columns. (Verified layers send a list parallel to ``columns``,
        which is not a subset.)"""
        if self.display_subset and self.subset_columns:
            return [c for c in self.subset_columns if c not in INTERNAL_COLUMNS]
        cols = [c for c in self.columns if c not in INTERNAL_COLUMNS]
        return cols[:DEFAULT_COLUMN_COUNT]

    def rekey(self, row: dict[str, Any]) -> dict[str, Any]:
        """Re-key a row from display alias to raw name, only when the mapping is one-to-one."""
        if not self.one_to_one:
            return dict(row)
        out: dict[str, Any] = {}
        for k, v in row.items():
            out[self._by_display.get(k, k)] = v
        return out


def _dedupe_pairs(columns: list[Any], display: list[Any] | None) -> tuple[list[str], dict[str, str], bool]:
    cols: list[str] = []
    disp: dict[str, str] = {}
    have_parallel = isinstance(display, list) and len(display) == len(columns)
    for i, raw_c in enumerate(columns):
        if not isinstance(raw_c, str):
            continue
        # Column names are server strings too; they are sanitized like every other one
        # (row keys go through the same function, so lookups stay consistent).
        c = sanitize_text(raw_c, CAP_NAME) or ""
        if not c or c in disp:
            continue
        cols.append(c)
        d = display[i] if have_parallel and isinstance(display[i], str) else c
        disp[c] = d
    subset = isinstance(display, list) and not have_parallel and 0 < len(display) < len(columns)
    return cols, disp, subset


def field_info_from_response(table: str, payload: dict[str, Any], *, now: float = 0.0) -> FieldInfo:
    """Build FieldInfo from any /ogc/attributes response (rows are ignored)."""
    columns = payload.get("columns")
    if not isinstance(columns, list):
        raise EnviroDataError("upstream_error", "attribute response has no column list",
                              endpoint_template="/ogc/attributes/{table}")
    display_cols = payload.get("display_columns")
    cols, disp, subset = _dedupe_pairs(columns, display_cols if isinstance(display_cols, list) else None)
    aliases = payload.get("column_aliases")
    # Fall back to column_aliases (raw -> alias) when display_columns is not parallel, ignoring the quirks.
    if (not isinstance(display_cols, list) or len(display_cols) != len(columns)) and isinstance(aliases, dict):
        for raw, al in aliases.items():
            if raw in disp and isinstance(al, str) and (raw, al) not in ALIAS_QUIRKS:
                disp[raw] = al
    # Sanitize display names (they are server strings used as keys).
    disp = {raw: sanitize_text(d, CAP_NAME) or raw for raw, d in disp.items()}
    subset_cols: list[str] = []
    if subset and isinstance(display_cols, list):
        # A real subset: entries are raw names or display aliases; map each to its raw column.
        by_alias = {d: raw for raw, d in disp.items()}
        for entry in display_cols:
            name = sanitize_text(entry, CAP_NAME) if isinstance(entry, str) else None
            raw_name = name if name in disp else by_alias.get(name or "")
            if raw_name and raw_name not in subset_cols:
                subset_cols.append(raw_name)
    # One-to-one: display names unique, and no display name equal to a *different* raw name.
    seen: dict[str, str] = {}
    one_to_one = True
    warning = None
    for raw in cols:
        d = disp[raw]
        if d in seen and seen[d] != raw:
            one_to_one = False
            warning = "two columns share a display alias; rows keep their alias keys"
            break
        seen[d] = raw
        if d != raw and d in disp:
            one_to_one = False
            warning = "a display alias equals another raw column name; rows keep their alias keys"
            break
    total = payload.get("total_count")
    total_count = total if isinstance(total, int) and not isinstance(total, bool) else None
    return FieldInfo(
        table=table, columns=cols, display=disp, total_count=total_count, one_to_one=one_to_one,
        collision_warning=warning, display_subset=bool(subset_cols), subset_columns=subset_cols, fetched_at=now,
    )


class FieldCache:
    def __init__(self, client: Any, *, clock: Callable[[], float] = time.time) -> None:
        self._client = client
        self._clock = clock
        self._cache: dict[str, FieldInfo] = {}
        self._lock = asyncio.Lock()

    def now(self) -> float:
        return self._clock()

    def cached(self, table: str) -> FieldInfo | None:
        fi = self._cache.get(table)
        if fi is not None and self._clock() - fi.fetched_at < TTL_S:
            return fi
        return None

    async def get(self, table: str) -> FieldInfo:
        fi = self.cached(table)
        if fi is not None:
            return fi
        async with self._lock:
            fi = self.cached(table)
            if fi is not None:
                return fi
            payload = await self._client.get_json(f"/ogc/attributes/{table}", {"limit": 1})
            if not isinstance(payload, dict):
                raise EnviroDataError("upstream_error", "attribute response is not an object",
                                      endpoint_template="/ogc/attributes/{table}")
            fi = field_info_from_response(table, payload, now=self._clock())
            # The returned row is discarded: only metadata is kept.
            self._cache[table] = fi
            return fi

    def remember(self, fi: FieldInfo) -> None:
        self._cache[fi.table] = fi
