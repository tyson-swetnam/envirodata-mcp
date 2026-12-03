"""``query_features`` geometry output: fetch, match and shape (design §9.1 "Geometry modes", §10.1).

After a page of rows is read, the ids of its rows go to ``POST /ogc/geometry/{table}``
(``{"ids": [...]}``, batches of <= 1000; verified shape in eval addendum #11) and the
geometries are matched back by row ``id``. Parsing, summaries and simplification live in
``geo/features.py``; this module only does the I/O and builds the output pieces.

- ``summary``: each row gets ``geometry_summary: {bbox, area_km2, vertex_count}`` (or null).
- ``full``: the rows become the properties of a GeoJSON FeatureCollection within the page's
  vertex budget; if it cannot fit, the page falls back to ``summary`` with a hint to use
  ``download_layer``. The budget is 5,000 vertices or less: the geometry must also fit the
  result size budget (``ENVIRODATA_MAX_RESULT_CHARS``), or the result-size cut would drop every
  feature and paging would stall. See ``full_vertex_budget``.
- Rows whose id is missing from the response (or has a null geometry) get geometry null and
  one warning for the page.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..catalog.store import LayerRecord
from ..geo.features import (
    FULL_DECIMALS,
    FULL_VERTEX_BUDGET,
    GEOMETRY_TEMPLATE,
    FullFit,
    ParsedGeometry,
    batch_count,
    batches,
    count_vertices,
    fit_full,
    id_key,
    parse_geometry_response,
    summarize,
)
from ..models import GeometryInfo
from ..safety.budget import SAFETY_MARGIN, serialize
from ..safety.provenance import CallContext
from .common import AppState

SUMMARY_KEY = "geometry_summary"
MAX_GEOMETRY_LIMIT = 100  # design §9.1: limit <= 100 with geometry
MISSING_WARNING = "{n} of {total} rows have no geometry in the site's geometry response; their geometry is null"
NO_ID_WARNING = "the rows have no id column, so their geometry cannot be fetched; geometry is null"
FALLBACK_WARNING = (
    "full geometry does not fit the {budget:,}-vertex budget and the result size budget even when simplified, so "
    "geometry summaries are returned instead; use a smaller limit, or download_layer for full geometry"
)
# One 5-decimal lon/lat position in compact JSON: "[-106.12345,35.12345],".
CHARS_PER_VERTEX = 22
# Room kept in one result copy for everything but the geometries: meta (about 1,500 chars for
# query_features), the result envelope (about 1,100) and the first feature's properties.
GEOMETRY_RESERVE_CHARS = 3_500
_FIT_ATTEMPTS = 4


def full_geometry_chars(max_result_chars: int) -> int:
    """Characters the page's geometries may use: one result copy (half of ``max_result_chars``,
    as ``run_tool`` budgets it) less the reserve. 6,436 at the default 20,000."""
    return max(0, max_result_chars // 2 - SAFETY_MARGIN - GEOMETRY_RESERVE_CHARS)


def full_vertex_budget(max_result_chars: int) -> int:
    """The page's vertex budget: 5,000, or less when the result size budget is smaller."""
    return min(FULL_VERTEX_BUDGET, full_geometry_chars(max_result_chars) // CHARS_PER_VERTEX)


def geometry_requests(geometry: str, limit: int) -> int:
    """Geometry batch requests a page of at most ``limit`` rows can need (for the estimate)."""
    return batch_count(limit) if geometry != "none" and limit > 0 else 0


@dataclass
class GeometryOutput:
    mode: str  # the mode actually returned: none | summary | full
    rows: list[dict[str, Any]]
    features: dict[str, Any] | None = None
    info: GeometryInfo | None = None
    warnings: list[str] = field(default_factory=list)


async def _fetch(state: AppState, call: CallContext, rec: LayerRecord,
                 ids: list[Any]) -> dict[Any, ParsedGeometry | None]:
    out: dict[Any, ParsedGeometry | None] = {}
    wanted = {id_key(i) for i in ids}
    total = [0]  # vertices parsed across all batches of this call
    path = f"/ogc/geometry/{rec.name}"
    for batch in batches(ids):
        payload = await state.client.post_json(path, {"ids": batch})
        call.mark_retrieved()
        parse_geometry_response(payload, wanted, out, total)
    call.add_provenance(rec, GEOMETRY_TEMPLATE)
    return out


async def attach_geometry(state: AppState, call: CallContext, rec: LayerRecord, rows: list[dict[str, Any]],
                          geometry: str) -> GeometryOutput:
    """Add geometry to a page of (already projected) rows in the requested mode."""
    if geometry == "none":
        return GeometryOutput("none", rows)
    keys = [id_key(r.get("id")) for r in rows]
    ids: list[Any] = []
    seen: set[Any] = set()
    for r, k in zip(rows, keys, strict=True):
        if k is not None and k not in seen:
            seen.add(k)
            ids.append(r["id"])
    warnings: list[str] = []
    parsed: list[ParsedGeometry | None] = [None] * len(rows)
    if rows and not ids:
        warnings.append(NO_ID_WARNING)
    elif ids:
        got = await _fetch(state, call, rec, ids)
        parsed = [got.get(k) if k is not None else None for k in keys]
        missing = sum(1 for p in parsed if p is None)
        if missing:
            warnings.append(MISSING_WARNING.format(n=missing, total=len(rows)))
    missing_n = sum(1 for p in parsed if p is None)

    budget = full_vertex_budget(state.settings.max_result_chars)
    if geometry == "full":
        fit, budget = _fit_to_chars(parsed, budget, full_geometry_chars(state.settings.max_result_chars))
        if fit is not None:
            feats = [
                {"type": "Feature", "id": r.get("id"), "properties": r, "geometry": g}
                for r, g in zip(rows, fit.geometries, strict=True)
            ]
            info = GeometryInfo(requested="full", returned="full", vertex_count=fit.vertex_count,
                                vertex_budget=budget, simplified=fit.simplified,
                                tolerance_m=fit.tolerance_m, decimals=FULL_DECIMALS, missing=missing_n)
            return GeometryOutput("full", [], {"type": "FeatureCollection", "features": feats}, info, warnings)
        warnings.append(FALLBACK_WARNING.format(budget=budget))

    out_rows = []
    for r, p in zip(rows, parsed, strict=True):
        out_rows.append({**r, SUMMARY_KEY: summarize(p) if p is not None else None})
    info = GeometryInfo(requested=geometry, returned="summary",  # type: ignore[arg-type]
                        vertex_count=sum(p.vertex_count for p in parsed if p is not None), missing=missing_n,
                        vertex_budget=budget if geometry == "full" else None)
    return GeometryOutput("summary", out_rows, None, info, warnings)


def _fit_to_chars(parsed: list[ParsedGeometry | None], budget: int,
                  max_chars: int) -> tuple[FullFit | None, int]:
    """Fit the page for ``max_chars`` of serialized geometry; return the fit (or None) and the
    vertex budget it was made for.

    1. Simplify to ``budget`` (derived from ``max_chars``); the per-vertex estimate can be low
       (many tiny parts, per-feature overhead), so an oversized fit is simplified further while
       that still helps.
    2. Geometry that cannot be simplified that far (points, many small features) is fitted to
       ``FULL_VERTEX_BUDGET`` instead: the result-size cut then drops features from the end of
       the page, which pages on normally.
    3. A single geometry larger than ``max_chars`` would make that cut empty the page, so then
       None (the caller falls back to summary).
    """
    fit = fit_full(parsed, budget=budget) if budget >= 1 else None
    if fit is not None:
        for _ in range(_FIT_ATTEMPTS):
            size = len(serialize(fit.geometries))
            if size <= max_chars or fit.vertex_count < 2:
                break
            smaller_budget = min(fit.vertex_count - 1, int(fit.vertex_count * max_chars / size))
            smaller = fit_full(parsed, budget=smaller_budget)
            if smaller is None:  # cannot simplify further
                break
            fit, budget = smaller, smaller_budget
    else:
        budget = FULL_VERTEX_BUDGET
        fit = fit_full(parsed, budget=budget)
    if fit is None:
        return None, budget
    if max((len(serialize(g)) for g in fit.geometries if g is not None), default=0) > max_chars:
        return None, budget
    return fit, budget


def empty_geometry(geometry: str, max_result_chars: int) -> GeometryOutput:
    """Count-only pages (limit=0, or no rows): no request, an empty output in the requested mode."""
    if geometry == "none":
        return GeometryOutput("none", [])
    info = GeometryInfo(requested=geometry, returned=geometry, vertex_count=0,  # type: ignore[arg-type]
                        vertex_budget=full_vertex_budget(max_result_chars) if geometry == "full" else None,
                        decimals=FULL_DECIMALS if geometry == "full" else None)
    fc = {"type": "FeatureCollection", "features": []} if geometry == "full" else None
    return GeometryOutput(geometry, [], fc, info)


def count_page_vertices(data: dict[str, Any]) -> int:
    """Vertices in a serialized page's FeatureCollection (recomputed after a result-size cut)."""
    fc = data.get("features")
    feats = fc.get("features") if isinstance(fc, dict) else None
    return sum(count_vertices(f.get("geometry")) for f in feats or [] if isinstance(f, dict))
