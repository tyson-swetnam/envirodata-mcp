"""Result-size budget, enforced after serialization (design §9, §10.1).

The whole serialized result, ``meta`` included, must fit within ``ENVIRODATA_MAX_RESULT_CHARS``.
Cut order: (1) string cells in rows (and in GeoJSON Feature ``properties``), cut below their
500 cap; (2) rows, from the end; (3) features, from the end; then, as a last resort, any
other list from the end. Every cut sets ``truncated: true``; the caller's ``finalize`` hook
recomputes paging fields such as ``returned_count`` and ``next_offset``.

``meta`` is compacted too, because provenance grows with each layer (up to 35 for
identify_point): before any row is cut, ``meta`` may use at most half the budget (source
links are dropped from provenance entries, first beyond the third entry, then everywhere);
as a last resort provenance entries are reduced to their required keys and then dropped from
the end. Any meta cut sets ``meta.provenance_truncated`` (and ``provenance_omitted``) and a
warning.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from typing import Any

Path = tuple[str, ...]
CELL_CAPS = (200, 100, 50, 20)
# Reserve for fields the finalize hook may grow (counts, offsets) and the text wrapper.
SAFETY_MARGIN = 64


def serialize(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str)


def size_of(data: Any) -> int:
    return len(serialize(data))


def _lists_at(data: Any, path: Path) -> Iterator[list[Any]]:
    if not path:
        if isinstance(data, list):
            yield data
        return
    head, rest = path[0], path[1:]
    if head == "*":
        if isinstance(data, list):
            for item in data:
                yield from _lists_at(item, rest)
        return
    if isinstance(data, dict) and head in data:
        yield from _lists_at(data[head], rest)


def _cut_cells(rows: list[Any], cap: int) -> bool:
    """Cut long string cells of each row; a GeoJSON Feature's cells are its ``properties``."""
    changed = False
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get("type") == "Feature" and isinstance(row.get("properties"), dict):
            row = row["properties"]
        for k, v in row.items():
            if isinstance(v, str) and len(v) > cap + 24:
                row[k] = v[:cap] + f"…[truncated {len(v) - cap} chars]"
                changed = True
    return changed


def _pop_until(data: dict[str, Any], lists: list[list[Any]], limit: int,
               finalize: Callable[[dict[str, Any]], None] | None) -> bool:
    """Pop items from the end of the longest list until the result fits."""
    while size_of(data) > limit:
        candidates = [lst for lst in lists if lst]
        if not candidates:
            return False
        longest = max(candidates, key=len)
        excess = size_of(data) - limit
        removed = 0
        # Remove roughly enough items in one go, then re-measure.
        while longest and removed < excess:
            removed += len(serialize(longest.pop())) + 1
        data["truncated"] = True
        if finalize:
            finalize(data)
    return True


def _all_lists(data: Any, skip: frozenset[str] = frozenset({"meta"})) -> list[list[Any]]:
    out: list[list[Any]] = []
    if isinstance(data, dict):
        for k, v in data.items():
            if k in skip:
                continue
            if isinstance(v, list):
                out.append(v)
            out.extend(_all_lists(v, frozenset()))
    elif isinstance(data, list):
        for v in data:
            out.extend(_all_lists(v, frozenset()))
    return out


PROVENANCE_WARNING = "provenance shortened to fit the result size budget"
_PROV_REQUIRED = ("layer_id", "table", "title", "endpoint")
_PROV_KEEP_MIN = ("layer_id", "table", "title", "endpoint", "volatile", "cadence_note", "hidden")


def _meta(data: dict[str, Any]) -> dict[str, Any] | None:
    m = data.get("meta")
    return m if isinstance(m, dict) else None


def _mark_meta_cut(meta: dict[str, Any]) -> None:
    meta["provenance_truncated"] = True
    warnings = meta.setdefault("warnings", [])
    if PROVENANCE_WARNING not in warnings:
        warnings.append(PROVENANCE_WARNING)


def _drop_links(meta: dict[str, Any], start: int) -> bool:
    changed = False
    for p in (meta.get("provenance") or [])[start:]:
        if isinstance(p, dict) and p.get("original_sources"):
            p["original_sources"] = []
            changed = True
    if changed:
        _mark_meta_cut(meta)
    return changed


def _minimal_provenance(meta: dict[str, Any]) -> bool:
    changed = False
    prov = meta.get("provenance") or []
    for i, p in enumerate(prov):
        if not isinstance(p, dict):
            continue
        slim = {k: p[k] for k in _PROV_KEEP_MIN if k in p and (k in _PROV_REQUIRED or p[k])}
        if isinstance(slim.get("title"), str) and len(slim["title"]) > 60:
            slim["title"] = slim["title"][:60] + "…"
        if slim != p:
            prov[i] = slim
            changed = True
    if changed:
        _mark_meta_cut(meta)
    return changed


def compact_meta(data: dict[str, Any], meta_limit: int, *, last_resort: bool, total_limit: int) -> None:
    """Shrink ``meta.provenance`` until meta fits ``meta_limit`` (and, as a last resort, the
    whole result fits ``total_limit``)."""
    meta = _meta(data)
    if meta is None:
        return

    def fits() -> bool:
        return size_of(meta) <= meta_limit and (not last_resort or size_of(data) <= total_limit)

    if fits():
        return
    _drop_links(meta, 3)
    if fits():
        return
    _drop_links(meta, 0)
    if fits() or not last_resort:
        return
    _minimal_provenance(meta)
    prov = meta.get("provenance") or []
    while not fits() and len(prov) > 1:
        prov.pop()
        meta["provenance_omitted"] = int(meta.get("provenance_omitted") or 0) + 1
        _mark_meta_cut(meta)


def enforce_result_budget(
    data: dict[str, Any],
    max_chars: int,
    *,
    row_paths: tuple[Path, ...] = (),
    feature_paths: tuple[Path, ...] = (),
    finalize: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    limit = max(1000, max_chars - SAFETY_MARGIN)
    if size_of(data) <= limit:
        return data

    # 0. meta may use at most half of the budget before any data is cut.
    compact_meta(data, limit // 2, last_resort=False, total_limit=limit)
    if size_of(data) <= limit:
        return data

    row_lists = [lst for p in row_paths for lst in _lists_at(data, p)]
    feature_lists = [lst for p in feature_paths for lst in _lists_at(data, p)]

    # 1. string cells
    for cap in CELL_CAPS:
        changed = False
        for lst in row_lists + feature_lists:
            changed |= _cut_cells(lst, cap)
        if changed:
            data["truncated"] = True
            if finalize:
                finalize(data)
        if size_of(data) <= limit:
            return data

    # 2. rows, 3. features
    if row_lists and _pop_until(data, row_lists, limit, finalize) and size_of(data) <= limit:
        return data
    if feature_lists and _pop_until(data, feature_lists, limit, finalize) and size_of(data) <= limit:
        return data

    # 4. last resort: any other list (never meta), then long strings anywhere outside meta,
    #    then meta itself (provenance reduced to required keys, then dropped from the end).
    _pop_until(data, _all_lists(data), limit, finalize)
    if size_of(data) > limit:
        _truncate_strings(data, 200)
        data["truncated"] = True
        if finalize:
            finalize(data)
    if size_of(data) > limit:
        compact_meta(data, limit, last_resort=True, total_limit=limit)
        data["truncated"] = True
    return data


def _truncate_strings(data: Any, cap: int) -> None:
    if isinstance(data, dict):
        for k, v in data.items():
            if k == "meta":
                continue
            if isinstance(v, str) and len(v) > cap + 24:
                data[k] = v[:cap] + f"…[truncated {len(v) - cap} chars]"
            else:
                _truncate_strings(v, cap)
    elif isinstance(data, list):
        for i, v in enumerate(data):
            if isinstance(v, str) and len(v) > cap + 24:
                data[i] = v[:cap] + f"…[truncated {len(v) - cap} chars]"
            else:
                _truncate_strings(v, cap)
