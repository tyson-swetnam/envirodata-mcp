"""Paging and counting helpers for multi-part AOIs queried part by part (design §3.4, §9.1).

The site applies ``offset``/``limit`` to each part's query separately, so ``query_features``
pages with an opaque cursor that encodes ``{part, offset}`` instead of a scalar offset.

- **Cursor.** URL-safe base64 of a small JSON object ``{v, p, o, q, c}``: ``p`` is the part
  index, ``o`` the offset in that part, ``q`` a fingerprint of the query (layer, AOI geometry,
  filters, logic, order and selected fields) so a cursor cannot be replayed against another
  query, and ``c`` a checksum that catches edited cursors. It is an integrity check, not a
  secret: everything in it is also controllable through the tool's arguments.
- **Pages.** A page starts at the cursor's part and offset. If that part has fewer rows left
  than ``limit``, the page continues into the next parts at offset 0 until it is full (local
  choice: it saves calls when parts are small). Rows are tagged ``aoi_part`` and duplicates
  are removed within a page by ``id``; a feature in two parts can still appear on two pages.
- **Counts.** ``total_count_by_part`` is exact per part; ``total_count_upper_bound`` is their
  sum. When the sum is at most ``UNION_ID_CAP`` the exact union comes from ``ids_only=1``
  (verified to obey ``limit``; eval addendum #6); a ``truncated`` id list makes it a lower
  bound (``approximate``). Above the cap the count is the upper bound.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from typing import Any

import shapely

from ..client.errors import EnviroDataError

CURSOR_VERSION = 1
MAX_CURSOR_OFFSET = 1_000_000
# Local choice: request ids_only per part only while the parts' total is at most this many.
UNION_ID_CAP = 10_000
CURSOR_HINT = "pass next_cursor from the previous page unchanged, with the same layer, aoi, filters, order and fields"


def _checksum(p: int, o: int, q: str) -> str:
    return hashlib.sha256(f"{CURSOR_VERSION}:{p}:{o}:{q}".encode()).hexdigest()[:8]


def encode_cursor(part: int, offset: int, fingerprint: str) -> str:
    body = {"v": CURSOR_VERSION, "p": part, "o": offset, "q": fingerprint, "c": _checksum(part, offset, fingerprint)}
    raw = json.dumps(body, separators=(",", ":"), sort_keys=True).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str, parts: int | None = None) -> tuple[int, int, str]:
    """Return ``(part, offset, fingerprint)``; malformed or edited cursors are ``invalid_input``."""
    bad = EnviroDataError("invalid_input", "the cursor is malformed or was modified", hint=CURSOR_HINT)
    s = cursor.strip()
    if not s or len(s) > 500:
        raise bad
    try:
        raw = base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
        body = json.loads(raw.decode())
    except (binascii.Error, ValueError, UnicodeDecodeError):
        raise bad from None
    if not isinstance(body, dict) or body.get("v") != CURSOR_VERSION:
        raise bad
    p, o, q, c = body.get("p"), body.get("o"), body.get("q"), body.get("c")
    if not (isinstance(p, int) and not isinstance(p, bool) and isinstance(o, int) and not isinstance(o, bool)
            and isinstance(q, str) and isinstance(c, str)):
        raise bad
    if p < 0 or not (0 <= o <= MAX_CURSOR_OFFSET) or c != _checksum(p, o, q):
        raise bad
    if parts is not None and p >= parts:
        raise bad
    return p, o, q


def query_fingerprint(*, table: str, geometry: Any, filters: list[tuple[str, str, Any]], logic: str,
                      order_by: str | None, order_dir: str, fields: list[str] | None) -> str:
    """A short digest of everything that defines the row set and its order."""
    geom_digest = hashlib.sha256(shapely.to_wkb(shapely.normalize(geometry), output_dimension=2)).hexdigest()
    body = {
        "t": table, "g": geom_digest, "f": [[f, op, v] for f, op, v in filters], "l": logic if filters else None,
        "o": [order_by, order_dir] if order_by else None, "s": fields,
    }
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()[:16]


def next_position(totals: list[int], part: int, offset: int) -> tuple[int, int] | None:
    """Where the next page starts: later in ``part``, else the next non-empty part at offset 0."""
    if offset < totals[part]:
        return part, offset
    for k in range(part + 1, len(totals)):
        if totals[k] > 0:
            return k, 0
    return None


SKIPPED_ROW_WARNING = (
    "a row too large for the result size budget was left out; next_offset/next_cursor continue after it "
    "(request fewer fields, geometry=\"summary\", or use download_layer)"
)


def note_skipped_row(data: dict[str, Any]) -> None:
    meta = data.get("meta")
    if isinstance(meta, dict):
        warnings = meta.setdefault("warnings", [])
        if isinstance(warnings, list) and SKIPPED_ROW_WARNING not in warnings:
            warnings.append(SKIPPED_ROW_WARNING)


def page_rows(data: dict[str, Any]) -> list[Any]:
    """The page's rows: ``rows``, or the Feature properties when geometry="full" returned features."""
    fc = data.get("features")
    if isinstance(fc, dict) and isinstance(fc.get("features"), list):
        return [f.get("properties") if isinstance(f, dict) else None for f in fc["features"]]
    return data.get("rows") or []


def finalize_cursor(data: dict[str, Any]) -> bool:
    """After the result budget cut rows, recompute ``returned_count`` and ``next_cursor``.

    Returns False when ``data`` is not a per-part page. The resume point is computed from the
    rows that remain: the last row's part, at the page's start offset (for the first part)
    plus the number of kept rows of that part. Dropped duplicates can only make this earlier
    than the true position, so rows may repeat but are never skipped.
    """
    totals = data.get("total_count_by_part")
    cur = data.get("cursor")
    if not isinstance(totals, list) or not isinstance(cur, str):
        return False
    prev = data.get("returned_count")
    rows = page_rows(data)
    data["returned_count"] = len(rows)
    try:
        p, o, q = decode_cursor(cur, len(totals))
    except EnviroDataError:  # pragma: no cover - our own cursor
        return True
    t = [x if isinstance(x, int) else 0 for x in totals]
    if not rows:
        if not (isinstance(prev, int) and prev > 0):
            return True  # the page had no rows to cut: keep its own next_cursor
        # The cut emptied the page: its first row does not fit even alone. Skip just that row,
        # so next_cursor never repeats the cursor just requested (an endless paging loop).
        pos = next_position(t, p, o + 1)
        note_skipped_row(data)
    else:
        last = rows[-1].get("aoi_part") if isinstance(rows[-1], dict) else None
        if not isinstance(last, int) or not 0 <= last < len(t):
            return True
        kept = sum(1 for r in rows if isinstance(r, dict) and r.get("aoi_part") == last)
        pos = next_position(t, last, (o if last == p else 0) + kept)
    data["next_cursor"] = encode_cursor(pos[0], pos[1], q) if pos else None
    return True


def union_from_ids(id_lists: list[tuple[list[Any], bool, int]]) -> tuple[int, bool]:
    """Union size of per-part id lists ``(ids, truncated, part_total)``; flag True if exact."""
    seen: set[Any] = set()
    exact = True
    for ids, truncated, total in id_lists:
        if truncated or len(ids) < total:
            exact = False
        for i in ids:
            seen.add(json.dumps(i, sort_keys=True) if isinstance(i, dict | list) else i)
    return len(seen), exact
