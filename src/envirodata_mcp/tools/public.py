"""Public, read-only tool implementations (M1a; design §9.1).

Each ``*_impl`` takes the app state, the per-call context and validated arguments, and
returns a Pydantic result model. ``server.py`` wraps them as MCP tools.
"""

from __future__ import annotations

import contextlib
import json
import re
from functools import partial
from typing import Any

import anyio
from shapely.geometry import Point

from .. import PRODUCTION_ORIGIN
from ..catalog.fields import INTERNAL_COLUMNS, FieldInfo, field_info_from_response
from ..catalog.legend import build_legend
from ..catalog.search import search
from ..catalog.store import Catalog, LayerRecord
from ..client.errors import BudgetExhausted, EnviroDataError
from ..client.http import request_line_length
from ..geo.aoi import FileAOI, PreparedAOI, ProjectAOI, prepare_aoi
from ..geo.axis import check_lonlat, outside_nm_warning, reject_swapped
from ..geo.buffer import FT_TO_M, buffer_feet
from ..geo.coords import parse_coordinates
from ..geo.encode import (
    REQUEST_LINE_BUDGET,
    EncodedAOI,
    combine_encodings,
    encode_for_attributes,
    encode_parts,
)
from ..models import (
    CATEGORIES,
    COMPARISON_OPERATORS,
    NO_VALUE_OPERATORS,
    AOISummary,
    DownloadLinkResult,
    DownloadSaveResult,
    FeatureCollectionOut,
    FieldOut,
    FieldValuesResult,
    Filter,
    GeocodeResult,
    IdentifyLayerResult,
    IdentifyPointResult,
    LayerBrief,
    LayerInfoResult,
    ParsedCoordinates,
    PlaceResult,
    QueryFeaturesResult,
    SavedMapLayer,
    SavedMapResult,
    SearchHit,
    SearchLayersResult,
    SummarizeAreaResult,
    SummaryLayer,
    UILegend,
)
from ..safety.disclaimer import ABSENCE_NOTE
from ..safety.provenance import CallContext
from ..safety.sanitize import (
    CAP_CELL,
    CAP_DESCRIPTION,
    CAP_NAME,
    sanitize_cell,
    sanitize_row,
    sanitize_text,
)
from .account import SAVED_MAP_SESSION_NOTE, prepare_project_aoi, project_aoi_requests, require_project_aoi_account
from .common import AppState, Progress, layer_brief, require_queryable
from .download import save_layer
from .geometry import (
    MAX_GEOMETRY_LIMIT,
    GeometryOutput,
    attach_geometry,
    count_page_vertices,
    empty_geometry,
    geometry_requests,
)
from .parts import (
    CURSOR_HINT,
    MAX_CURSOR_OFFSET,
    UNION_ID_CAP,
    decode_cursor,
    encode_cursor,
    finalize_cursor,
    next_position,
    note_skipped_row,
    page_rows,
    query_fingerprint,
    union_from_ids,
)

ATTR = "/ogc/attributes/{table}"
VALUES = "/ogc/attributes/{table}/values"
IDENTIFY = "/ogc/identify"
PLACENAME = "/explore/api/placename-search"
DOWNLOAD = "/data/download/layer/{id}"
SAVED_MAP = "/projects/api/saved-maps/by-uuid/{uuid}"

DOWNLOAD_FORMATS = ("geojson", "gpkg", "kml", "shp")
MAX_FILTERS = 10
MAX_FIELDS = 50
IDENTIFY_MAX_LAYERS = 35
SUMMARIZE_MAX_LAYERS = 20
FILTER_WARNING = (
    "filters did not reduce the count (total_count equals the layer's unfiltered total); this can be "
    "legitimate, but check the field names and values"
)
AOI_WARNING = (
    "the AOI did not reduce the count (total_count equals the layer's statewide total); this can be "
    "legitimate if every feature lies inside the area"
)
SORT_WARNING = "sort may not have been applied (the site's order_by/order_dir echo does not match)"
_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


async def _progress(progress: Progress | None, i: float, n: float | None, msg: str | None) -> None:
    if progress is None:
        return
    try:
        await progress(i, n, msg)
    except Exception:  # noqa: BLE001 - progress is best effort
        return


def _aoi_summary(prep: PreparedAOI, enc: EncodedAOI | None) -> AOISummary:
    d = prep.summary()
    if enc is not None:
        d["superset"] = bool(d["superset"] or enc.superset)  # a hull is a superset already
        d["simplified"] = enc.simplified
        d["tolerance_m"] = enc.tolerance_m
        d["holes_dropped"] = enc.holes_dropped or None
    return AOISummary(**d)


def _attr_path(rec: LayerRecord) -> str:
    return f"/ogc/attributes/{rec.name}"


async def prepare_aoi_for(state: AppState, aoi: Any, *, max_area_km2: float | None = None,
                          area_cap_for: str = "queries") -> PreparedAOI:
    """``prepare_aoi`` with the configured caps (the query area cap unless ``max_area_km2`` is
    given); file AOIs are read in a worker thread. A ``project`` AOI is resolved with the account
    (one ``/projects/{id}/detail`` request, counted in the call's budget; design §3.4, §6)."""
    cap = state.settings.max_query_aoi_km2 if max_area_km2 is None else max_area_km2
    if isinstance(aoi, ProjectAOI):
        return await prepare_project_aoi(state, aoi.project_id, max_area_km2=cap, area_cap_for=area_cap_for)
    fn = partial(prepare_aoi, aoi, max_area_km2=cap, files_dir=state.settings.files_dir,
                 area_cap_for=area_cap_for)
    if isinstance(aoi, FileAOI):
        return await anyio.to_thread.run_sync(fn)
    return fn()


PARTS_LINE_HINT = (
    "the AOI parts and filters together are too long for a URL; simplify the AOI, use a bbox, or use fewer filters"
)
UNION_UPPER_WARNING = (
    "the AOI parts' counts add up to more than {cap:,}, so total_count is their sum: an upper bound (a feature in "
    "several parts is counted once per part)"
)
UNION_LOWER_WARNING = "the site truncated an id list, so total_count (the union over the AOI parts) is a lower bound"
UNION_FAILED_WARNING = (
    "the union count over the AOI parts could not be computed; total_count is the sum of the per-part counts "
    "(an upper bound)"
)


async def _union_count(state: AppState, call: CallContext, path: str, base: dict[str, Any],
                       encs: list[EncodedAOI], totals: list[int], parts: list[int]) -> tuple[int, bool] | None:
    """Exact union of per-part matches via ``ids_only`` (eval addendum #6: it obeys ``limit``).

    ``limit`` is the part's total + 1 so a complete list is never reported as truncated.
    Returns ``(count, exact)``, or None if any request fails (the caller falls back to the sum).
    """
    lists: list[tuple[list[Any], bool, int]] = []
    keep = {k: v for k, v in base.items() if k not in ("limit", "offset", "order_by", "order_dir")}
    for i in parts:
        req = {**keep, "ids_only": 1, "limit": totals[i] + 1, "offset": 0, **encs[i].params}
        try:
            check_request_line(path, req, hint=PARTS_LINE_HINT)
            payload = await state.client.get_json(path, req)
        except EnviroDataError:  # BudgetExhausted included: degrade to the upper bound
            return None
        call.mark_retrieved()
        ids = payload.get("ids") if isinstance(payload, dict) else None
        if not isinstance(ids, list):
            return None
        lists.append((ids, bool(payload.get("truncated")), totals[i]))
    return union_from_ids(lists)


def _row_key(r: dict[str, Any]) -> Any:
    rid = r.get("id")
    return rid if isinstance(rid, int | str) and not isinstance(rid, bool) else None


def _as_int(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _features(payload: Any) -> list[dict[str, Any]]:
    feats = payload.get("features") if isinstance(payload, dict) else None
    if not isinstance(feats, list):
        raise EnviroDataError("upstream_error", "attribute response has no feature list", endpoint_template=ATTR)
    rows = []
    for f in feats:
        props = f.get("properties") if isinstance(f, dict) else None
        if isinstance(props, dict):
            rows.append(props)
    return rows


def _prepare_rows(raw_rows: list[dict[str, Any]], fi: FieldInfo) -> tuple[list[dict[str, Any]], str]:
    """Sanitize rows, then re-key alias -> raw only when the mapping is one-to-one."""
    rows = [sanitize_row(r, CAP_CELL) for r in raw_rows]
    if fi.one_to_one:
        return [fi.rekey(r) for r in rows], "raw"
    return rows, "alias"


FILTER_LINE_HINT = (
    "the filters are too long for the site's URL limit; use fewer filters or shorter values "
    "(get_field_values lists exact values)"
)


def check_request_line(path: str, params: dict[str, Any], hint: str = FILTER_LINE_HINT) -> None:
    """Fail before any I/O if the GET request line would exceed the 4,000-byte budget."""
    if request_line_length("GET", path, params) > REQUEST_LINE_BUDGET:
        raise EnviroDataError("too_large", "the request would exceed the site's URL length limit", hint=hint)


def layer_static_info(rec: LayerRecord) -> dict[str, Any]:
    """Catalog-only layer metadata shared by get_layer_info and the envirodata://layer resource."""
    links = rec.source_links  # cleaned and sanitized when the catalog was built
    return {
        "id": rec.id, "name": rec.name, "title": rec.title, "category": rec.category,
        "group_path": rec.group_path, "geometry_class": rec.geometry_class, "geometry_type": rec.geometry_type,
        "srid": rec.srid, "unique_column": rec.unique_column, "downloadable": rec.downloadable,
        "download_formats": list(DOWNLOAD_FORMATS) if rec.downloadable else [],
        "blocked_reason": None if rec.downloadable else (
            "hidden tables cannot be downloaded" if rec.hidden else "downloads are disabled for this layer by the site"
        ),
        "hidden": rec.hidden, "queryable": rec.queryable,
        "description": sanitize_text(rec.description_text, CAP_DESCRIPTION) or "",
        "source_links": [sanitize_text(u, 500, html=False) or "" for u in links[:3]],
        "source_links_total": len(links), "inferred_agency": rec.inferred_agency,
        "volatile": rec.volatile, "cadence_note": rec.cadence_note, "personal_data_note": rec.personal_data_note,
    }


def _project(rows: list[dict[str, Any]], cols: list[str], fi: FieldInfo, keyed_by: str) -> list[dict[str, Any]]:
    keys = cols if keyed_by == "raw" else [fi.display.get(c, c) for c in cols]
    return [{k: r[k] for k in keys if k in r} for r in rows]


# ---------------------------------------------------------------------------------------------
# search_layers
# ---------------------------------------------------------------------------------------------
async def search_layers_impl(
    state: AppState, call: CallContext, *, query: str | None, category: str | None, group: str | None,
    geometry: str | None, downloadable: bool | None, limit: int, progress: Progress | None = None,
) -> SearchLayersResult:
    cat = await state.get_catalog(call, progress)
    if category:
        for w in state.catalog.category_warnings:
            call.warn(w)
    hits = search(cat, query=query, category=category, group=group, geometry=geometry, downloadable=downloadable)
    results = [
        SearchHit(
            id=h.layer.id, name=h.layer.name, title=h.layer.title, category=h.layer.category,
            group_path=h.layer.group_path, geometry_class=h.layer.geometry_class,
            downloadable=h.layer.downloadable, hidden=h.layer.hidden, queryable=h.layer.queryable,
            score=round(h.score, 2), snippet=sanitize_text(h.snippet, 200) or "",
        )
        for h in hits[:limit]
    ]
    return SearchLayersResult(total=len(hits), results=results, truncated=len(hits) > limit,
                              meta=call.meta(data=False))


# ---------------------------------------------------------------------------------------------
# get_layer_info
# ---------------------------------------------------------------------------------------------
async def get_layer_info_impl(
    state: AppState, call: CallContext, *, layer: int | str, include_fields: bool, include_count: bool,
    include_legend: bool, progress: Progress | None = None,
) -> LayerInfoResult:
    cat = await state.get_catalog(call, progress)
    rec = cat.resolve(layer)
    fi: FieldInfo | None = None
    feature_count = None
    if include_count or include_fields:
        cached = state.fields.cached(rec.name)
        if include_count or cached is None:
            call.budget.check_estimate(1)
            payload = await state.client.get_json(_attr_path(rec), {"limit": 1})
            call.mark_retrieved()
            if not isinstance(payload, dict):
                raise EnviroDataError("upstream_error", "attribute response is not an object",
                                      endpoint_template=ATTR)
            fi = field_info_from_response(rec.name, payload, now=state.fields.now())
            state.fields.remember(fi)  # the row itself is discarded
            call.add_provenance(rec, ATTR)
        else:
            fi = cached
            call.warn("field list from the in-memory metadata cache (at most 24 h old)")
        if include_count:
            feature_count = fi.total_count
        if fi.collision_warning:
            call.warn(fi.collision_warning)
    if not call.provenance:
        call.add_provenance(rec, "catalog")
    legend = None
    if include_legend and rec.style is not None:
        lg = build_legend(rec.style, rec.title)
        legend = UILegend(**lg) if lg else None
    if rec.hidden:
        call.warn("hidden OGC table: not shown in the site's web map; exposed by ENVIRODATA_ENABLE_HIDDEN_TABLES")
    return LayerInfoResult(
        **layer_static_info(rec),
        fields=[FieldOut(name=c, alias=fi.alias(c)) for c in fi.columns if c not in INTERNAL_COLUMNS]
        if (fi and include_fields) else None,
        default_fields=fi.default_columns() if (fi and include_fields) else None,
        rows_keyed_by=("raw" if fi.one_to_one else "alias") if fi else None,
        feature_count=feature_count,
        ui_legend=legend,
        absence_note=ABSENCE_NOTE if feature_count == 0 else None,
        meta=call.meta(),
    )


# ---------------------------------------------------------------------------------------------
# filters
# ---------------------------------------------------------------------------------------------
def _coerce_number(v: Any) -> int | float:
    if isinstance(v, bool):
        raise EnviroDataError("invalid_filter", "comparison operators need a numeric value")
    if isinstance(v, int | float):
        return v
    if isinstance(v, str):
        s = v.strip()
        if re.fullmatch(r"[-+]?\d{1,18}", s):
            return int(s)
        try:
            f = float(s)
        except ValueError:
            f = float("nan")
        if f != f or f in (float("inf"), float("-inf")):
            raise EnviroDataError("invalid_filter", "comparison operators need a finite numeric value")
        return f
    raise EnviroDataError("invalid_filter", "comparison operators need a numeric value")


def validate_filter_values(filters: list[Filter]) -> list[tuple[str, str, Any]]:
    """Operator/value checks that need no field metadata (run before any I/O)."""
    if len(filters) > MAX_FILTERS:
        raise EnviroDataError("invalid_filter", f"at most {MAX_FILTERS} filters are allowed")
    out = []
    for f in filters:
        if f.operator in NO_VALUE_OPERATORS:
            out.append((f.field, f.operator, None))
            continue
        if f.value is None or (isinstance(f.value, str) and f.value == ""):
            raise EnviroDataError("invalid_filter", f"operator {f.operator} needs a value")
        if f.operator in COMPARISON_OPERATORS:
            out.append((f.field, f.operator, _coerce_number(f.value)))
        else:
            if isinstance(f.value, str) and len(f.value) > 500:
                raise EnviroDataError("invalid_filter", "filter values are limited to 500 characters")
            out.append((f.field, f.operator, f.value))
    return out


def serialize_filters(resolved: list[tuple[str, str, Any]], logic: str) -> str:
    """The site's format (eval §4.5): blank -> value null; notBlank -> value omitted."""
    items = []
    for raw, op, val in resolved:
        item: dict[str, Any] = {"field": raw, "operator": op}
        if op == "blank":
            item["value"] = None
        elif op != "notBlank":
            item["value"] = val
        items.append(item)
    body = {"group_logic": "OR", "groups": [{"logic": logic, "filters": items}]}
    return json.dumps(body, separators=(",", ":"), ensure_ascii=False)


def _unknown_field(name: str, fi: FieldInfo, what: str = "field") -> EnviroDataError:
    return EnviroDataError(
        "invalid_field", f"unknown {what} for this layer",
        details={"unknown": sanitize_text(name, 80), "valid_names": fi.valid_names(20)},
    )


# ---------------------------------------------------------------------------------------------
# query_features
# ---------------------------------------------------------------------------------------------
def _aoi_paging(call: CallContext, prep: PreparedAOI | None, cursor: str | None, offset: int) -> Any:
    """Emit the AOI's warnings and check cursor / offset against how the AOI is queried."""
    if prep:
        for w in prep.warnings:
            call.warn(w)
    per_part = prep is not None and prep.per_part
    if cursor is not None and not per_part:
        raise EnviroDataError("invalid_input", "cursor applies only to multi-part AOIs that are queried part by part",
                              hint="page with offset (next_offset) for this query")
    if per_part and offset:
        raise EnviroDataError("invalid_input", "offset is not used for multi-part AOIs queried part by part",
                              hint="page with cursor: pass next_cursor from the previous page")
    return decode_cursor(cursor, prep.query_parts) if (cursor is not None and prep is not None) else None


def _resolve_query_fields(
    fi: FieldInfo, flt: list[tuple[str, str, Any]], fields: list[str] | None, order_by: str | None,
) -> tuple[list[tuple[str, str, Any]], list[str] | None, str | None]:
    """Resolve filter, selected and order_by field names to the layer's raw names."""
    resolved: list[tuple[str, str, Any]] = []
    for name, op, val in flt:
        raw = fi.resolve(name)
        if raw is None:
            raise _unknown_field(name, fi, "filter field")
        resolved.append((raw, op, val))
    sel_raw: list[str] | None = None
    if fields:
        sel_raw = []
        for name in fields:
            raw = fi.resolve(name)
            if raw is None:
                raise _unknown_field(name, fi)
            if raw not in sel_raw:
                sel_raw.append(raw)
    order_raw: str | None = None
    if order_by:
        order_raw = fi.resolve(order_by)
        if order_raw is None:
            raise _unknown_field(order_by, fi, "order_by field")
    return resolved, sel_raw, order_raw


async def query_features_impl(
    state: AppState, call: CallContext, *, layer: int | str, aoi: Any, filters: list[Filter] | None,
    logic: str, fields: list[str] | None, order_by: str | None, order_dir: str, limit: int, offset: int,
    geometry: str, cursor: str | None = None, progress: Progress | None = None,
) -> QueryFeaturesResult:
    # ---- validation that needs no I/O -------------------------------------------------------
    if geometry != "none" and limit > MAX_GEOMETRY_LIMIT:
        raise EnviroDataError("invalid_input", f"limit is at most {MAX_GEOMETRY_LIMIT} when geometry is requested",
                              hint="page with a smaller limit, or use download_layer for the whole layer")
    if fields is not None and len(fields) > MAX_FIELDS:
        raise EnviroDataError("invalid_input", f"at most {MAX_FIELDS} fields may be requested")
    flt = validate_filter_values(filters or [])
    # A project AOI needs account requests (a login, GET /projects/{id}/detail): it is resolved
    # only after every check that needs no account request (design §10.4).
    project = isinstance(aoi, ProjectAOI)
    if project:
        require_project_aoi_account(state)
    prep = await prepare_aoi_for(state, aoi) if (aoi is not None and not project) else None
    cur = _aoi_paging(call, prep, cursor, offset) if not project else None

    cat = await state.get_catalog(call, progress)
    rec = cat.resolve(layer)
    require_queryable(rec)

    needs_fields = bool(flt or fields or order_by)
    fi_cached = state.fields.cached(rec.name)
    probe = needs_fields and fi_cached is None
    # Per part: one request for rows/count and at most one ids_only request for the union count;
    # plus the geometry batches for the page's ids (design §9.1). A project AOI's part count is
    # known only after its detail request, so its first estimate counts one part.
    n_req = 2 * prep.query_parts if (prep is not None and prep.per_part) else 1
    n_req += geometry_requests(geometry, limit)
    call.budget.check_estimate(n_req + (1 if probe else 0) + (project_aoi_requests(state) if project else 0),
                               what="this query")

    fi: FieldInfo | None = fi_cached
    if probe:
        fi = await state.fields.get(rec.name)
    resolved: list[tuple[str, str, Any]] = []
    sel_raw: list[str] | None = None
    order_raw: str | None = None
    if needs_fields:
        assert fi is not None
        resolved, sel_raw, order_raw = _resolve_query_fields(fi, flt, fields, order_by)

    if project:
        prep = await prepare_aoi_for(state, aoi)
        cur = _aoi_paging(call, prep, cursor, offset)
        n_req = 2 * prep.query_parts if prep.per_part else 1
        call.budget.check_estimate(n_req + geometry_requests(geometry, limit), what="this query")
    per_part = prep is not None and prep.per_part

    params: dict[str, Any] = {"limit": max(1, limit), "offset": offset}
    if resolved:
        params["filters"] = serialize_filters(resolved, logic)
    if order_raw:
        params["order_by"] = order_raw
        params["order_dir"] = order_dir
    enc = None
    path = _attr_path(rec)
    check_request_line(path, params)  # filters alone must fit (no AOI hint when there is no AOI)
    if prep is not None and per_part:
        return await _query_per_part(
            state, call, rec=rec, prep=prep, fi=fi, path=path, params=params, resolved=resolved, logic=logic,
            sel_raw=sel_raw, order_raw=order_raw, order_dir=order_dir, limit=limit, cur=cur, progress=progress,
            geometry=geometry,
        )
    if prep is not None:
        enc = encode_for_attributes(prep, path=path, other_params=params)
        for w in enc.warnings:
            call.warn(w)
        params.update(enc.params)
        check_request_line(path, params, hint="the AOI and filters together are too long for a URL; "
                                              "simplify the AOI, use a bbox, or use fewer filters")

    payload = await state.client.get_json(path, params)
    call.mark_retrieved()
    call.add_provenance(rec, ATTR)
    if not isinstance(payload, dict):
        raise EnviroDataError("upstream_error", "attribute response is not an object", endpoint_template=ATTR)
    resp_fi = field_info_from_response(rec.name, payload)
    if resp_fi.collision_warning:
        call.warn(resp_fi.collision_warning)
    total = _as_int(payload.get("total_count"))
    raw_rows = _features(payload) if limit > 0 else []
    rows, keyed_by = _prepare_rows(raw_rows[:limit], resp_fi)

    cols = sel_raw if sel_raw is not None else resp_fi.default_columns()
    if "id" in resp_fi.columns and "id" not in cols:
        cols = ["id", *cols]
    rows = _project(rows, cols, resp_fi, keyed_by)
    omitted = [c for c in resp_fi.columns if c not in cols and c not in INTERNAL_COLUMNS]
    geo = await _geometry_for(state, call, rec, rows, geometry)

    # ---- runtime checks ------------------------------------------------------------------------
    if order_raw:
        echo_by, echo_dir = payload.get("order_by"), payload.get("order_dir")
        alias = resp_fi.display.get(order_raw)
        if echo_by not in (order_raw, alias) or str(echo_dir or "").lower() != order_dir:
            call.warn(SORT_WARNING)
    baseline = fi.total_count if fi is not None else None
    if resolved and baseline is not None and total is not None and total == baseline and baseline > 0:
        call.warn(FILTER_WARNING)
    if prep is not None and not resolved and baseline is not None and total == baseline and baseline > 0:
        call.warn(AOI_WARNING)
    if rec.hidden:
        call.warn("hidden OGC table: not shown in the site's web map")

    returned = len(rows)
    next_offset = offset + returned if (limit > 0 and total is not None and offset + returned < total) else None
    result = QueryFeaturesResult(
        layer=LayerBrief(**layer_brief(rec)),
        total_count=total,
        returned_count=returned,
        offset=offset,
        next_offset=next_offset,
        rows_keyed_by=keyed_by,  # type: ignore[arg-type]
        columns=[{"name": c, "alias": resp_fi.alias(c)} for c in cols],  # type: ignore[misc]
        omitted_columns=omitted,
        **_geometry_fields(geo),
        aoi=_aoi_summary(prep, enc) if prep else None,
        absence_note=ABSENCE_NOTE if total == 0 else None,
        meta=call.meta(),
    )
    return result


async def _geometry_for(state: AppState, call: CallContext, rec: LayerRecord, rows: list[dict[str, Any]],
                        geometry: str) -> GeometryOutput:
    geo = (await attach_geometry(state, call, rec, rows, geometry) if rows
           else empty_geometry(geometry, state.settings.max_result_chars))
    for w in geo.warnings:
        call.warn(w)
    return geo


def _geometry_fields(geo: GeometryOutput) -> dict[str, Any]:
    return {
        "rows": geo.rows,
        "geometry_mode": geo.mode,
        "features": FeatureCollectionOut(**geo.features) if geo.features is not None else None,
        "geometry_info": geo.info,
    }


async def _query_per_part(
    state: AppState, call: CallContext, *, rec: LayerRecord, prep: PreparedAOI, fi: FieldInfo | None, path: str,
    params: dict[str, Any], resolved: list[tuple[str, str, Any]], logic: str, sel_raw: list[str] | None,
    order_raw: str | None, order_dir: str, limit: int, cur: tuple[int, int, str] | None,
    progress: Progress | None, geometry: str = "none",
) -> QueryFeaturesResult:
    """One page of a multi-part AOI queried part by part (design §3.4; paging rules in tools/parts.py)."""
    q = query_fingerprint(table=rec.name, geometry=prep.geometry, filters=resolved, logic=logic,
                          order_by=order_raw, order_dir=order_dir, fields=sel_raw)
    if cur is not None and cur[2] != q:
        raise EnviroDataError("invalid_input", "the cursor belongs to a different query (layer, AOI, filters, "
                                               "order or fields differ)", hint=CURSOR_HINT)
    p, o = (cur[0], cur[1]) if cur is not None else (0, 0)
    n = prep.query_parts
    # Each part is encoded once, sized for the widest request (a page or an id list), so page
    # and count requests send the same ring.
    widest = {**params, "ids_only": 1, "limit": max(limit, UNION_ID_CAP + 1), "offset": MAX_CURSOR_OFFSET}
    encs = encode_parts(prep, path=path, other_params=widest)
    agg = combine_encodings(encs)
    for w in agg.warnings:
        call.warn(w)

    totals: list[int] = []
    rows_out: list[dict[str, Any]] = []
    seen: set[Any] = set()
    need = limit
    keyed_by = "raw"
    resp_fi: FieldInfo | None = None
    cols: list[str] = []
    last_end: tuple[int, int] | None = None  # (part, end offset) of the last part rows were read from
    sort_checked = False
    for i in range(n):
        await _progress(progress, i, n, f"part {i + 1} of {n}")
        want = limit > 0 and i >= p and need > 0
        start = o if i == p else 0
        req = {**params, "limit": need if want else 1, "offset": start if want else 0, **encs[i].params}
        check_request_line(path, req, hint=PARTS_LINE_HINT)
        payload = await state.client.get_json(path, req)
        call.mark_retrieved()
        if not isinstance(payload, dict):
            raise EnviroDataError("upstream_error", "attribute response is not an object", endpoint_template=ATTR)
        total = _as_int(payload.get("total_count"))
        if total is None:
            raise EnviroDataError("upstream_error", "attribute response has no total_count", endpoint_template=ATTR)
        totals.append(total)
        if resp_fi is None:
            resp_fi = field_info_from_response(rec.name, payload)
            if resp_fi.collision_warning:
                call.warn(resp_fi.collision_warning)
            cols = sel_raw if sel_raw is not None else resp_fi.default_columns()
            if "id" in resp_fi.columns and "id" not in cols:
                cols = ["id", *cols]
        if not want:
            continue
        if order_raw and not sort_checked:
            sort_checked = True
            echo_by, echo_dir = payload.get("order_by"), payload.get("order_dir")
            if echo_by not in (order_raw, resp_fi.display.get(order_raw)) or str(echo_dir or "").lower() != order_dir:
                call.warn(SORT_WARNING)
        raw = _features(payload)[:need]
        # An empty answer before the part's end (data changed, or the site stopped early)
        # ends the part, so a cursor can never loop on it.
        last_end = (i, start + len(raw) if raw else max(start, total))
        need -= len(raw)
        rows, keyed_by = _prepare_rows(raw, resp_fi)
        for r in _project(rows, cols, resp_fi, keyed_by):
            key = _row_key(r)
            if key is not None and key in seen:
                continue  # the same feature from an earlier part of this page
            if key is not None:
                seen.add(key)
            r["aoi_part"] = i
            rows_out.append(r)
    assert resp_fi is not None

    pos = next_position(totals, *last_end) if last_end is not None else None
    upper = sum(totals)
    nonzero = [i for i, t in enumerate(totals) if t > 0]
    total_count, exactness = upper, "exact"
    if len(nonzero) > 1:
        if upper > UNION_ID_CAP:
            exactness = "upper_bound"
            call.warn(UNION_UPPER_WARNING.format(cap=UNION_ID_CAP))
        else:
            got = await _union_count(state, call, path, params, encs, totals, nonzero)
            if got is None:
                exactness = "upper_bound"
                call.warn(UNION_FAILED_WARNING)
            else:
                total_count, exact = got
                if not exact:
                    exactness = "approximate"
                    call.warn(UNION_LOWER_WARNING)

    baseline = fi.total_count if fi is not None else None
    if exactness == "exact" and baseline and total_count == baseline:
        call.warn(FILTER_WARNING if resolved else AOI_WARNING)
    if rec.hidden:
        call.warn("hidden OGC table: not shown in the site's web map")
    call.add_provenance(rec, ATTR)
    omitted = [c for c in resp_fi.columns if c not in cols and c not in INTERNAL_COLUMNS]
    geo = await _geometry_for(state, call, rec, rows_out, geometry)
    return QueryFeaturesResult(
        layer=LayerBrief(**layer_brief(rec)),
        total_count=total_count,
        count_exactness=exactness,  # type: ignore[arg-type]
        total_count_upper_bound=upper,
        total_count_by_part=totals,
        returned_count=len(rows_out),
        offset=None,
        next_offset=None,
        cursor=encode_cursor(p, o, q),
        next_cursor=encode_cursor(pos[0], pos[1], q) if pos else None,
        rows_keyed_by=keyed_by,  # type: ignore[arg-type]
        columns=[{"name": c, "alias": resp_fi.alias(c)} for c in cols],  # type: ignore[misc]
        omitted_columns=omitted,
        **_geometry_fields(geo),
        aoi=_aoi_summary(prep, agg),
        absence_note=ABSENCE_NOTE if total_count == 0 else None,
        meta=call.meta(),
    )


def finalize_query(data: dict[str, Any]) -> None:
    info = data.get("geometry_info")
    if isinstance(info, dict) and data.get("geometry_mode") == "full":
        info["vertex_count"] = count_page_vertices(data)  # after a result-size cut
    if finalize_cursor(data):  # multi-part page: next_cursor instead of next_offset
        return
    prev = data.get("returned_count")
    rows = page_rows(data)
    data["returned_count"] = len(rows)
    total = data.get("total_count")
    off = data.get("offset") or 0
    if not rows:
        if isinstance(prev, int) and prev > 0:
            # The cut emptied the page: its first row does not fit even alone. Skip just that row,
            # so next_offset never repeats the offset just requested (an endless paging loop).
            data["next_offset"] = off + 1 if isinstance(total, int) and off + 1 < total else None
            note_skipped_row(data)
        return  # (a page that had no rows to cut keeps its own next_offset)
    if isinstance(total, int) and off + len(rows) < total:
        data["next_offset"] = off + len(rows)


# ---------------------------------------------------------------------------------------------
# get_field_values
# ---------------------------------------------------------------------------------------------
async def get_field_values_impl(
    state: AppState, call: CallContext, *, layer: int | str, field: str, aoi: Any, limit: int,
    progress: Progress | None = None,
) -> FieldValuesResult:
    # A project AOI is resolved (login, GET /projects/{id}/detail) only after the layer and the
    # field are checked (design §10.4).
    project = isinstance(aoi, ProjectAOI)
    if project:
        require_project_aoi_account(state)
    prep = await prepare_aoi_for(state, aoi) if (aoi is not None and not project) else None
    if prep:
        for w in prep.warnings:
            call.warn(w)
    cat = await state.get_catalog(call, progress)
    rec = cat.resolve(layer)
    require_queryable(rec)
    probe = state.fields.cached(rec.name) is None
    n = prep.query_parts if prep is not None else 1  # one /values request per AOI part
    call.budget.check_estimate(n + (1 if probe else 0) + (project_aoi_requests(state) if project else 0),
                               what="this lookup")
    fi = await state.fields.get(rec.name)
    raw = fi.resolve(field)
    if raw is None:
        raise _unknown_field(field, fi)
    if project:
        prep = await prepare_aoi_for(state, aoi)
        for w in prep.warnings:
            call.warn(w)
        n = prep.query_parts
        call.budget.check_estimate(n, what="this lookup")
    path = f"/ogc/attributes/{rec.name}/values"
    params: dict[str, Any] = {"field": raw}
    check_request_line(path, params, hint="the field name is too long for a URL")
    encs: list[EncodedAOI | None] = [None]
    enc = None
    if prep is not None:
        encs = list(encode_parts(prep, path=path, other_params=params))
        enc = combine_encodings(encs)  # type: ignore[arg-type]
        for w in enc.warnings:
            call.warn(w)
    server_trunc = False
    clean: list[Any] = []
    seen: set[str] = set()
    for i, e in enumerate(encs):
        if n > 1:
            await _progress(progress, i, n, f"part {i + 1} of {n}")
        payload = await state.client.get_json(path, {**params, **(e.params if e is not None else {})})
        call.mark_retrieved()
        if isinstance(payload, dict):
            values = payload.get("values")
            server_trunc = server_trunc or bool(payload.get("truncated"))
        else:
            values = payload
        if not isinstance(values, list):
            raise EnviroDataError("upstream_error", "values response has no value list", endpoint_template=VALUES)
        for v in values:
            c = sanitize_cell(v, CAP_CELL)
            key = json.dumps(c, sort_keys=True, default=str)
            if key not in seen:  # distinct across AOI parts
                seen.add(key)
                clean.append(c)
    call.add_provenance(rec, VALUES)
    if n > 1:
        with contextlib.suppress(TypeError):  # mixed types keep their first-seen order
            clean.sort()
    truncated = server_trunc or len(clean) > limit
    clean = clean[:limit]
    if server_trunc:
        call.warn("the site returns at most 1000 distinct values; the list is incomplete")
    return FieldValuesResult(
        layer=LayerBrief(**layer_brief(rec)), field=raw, alias=fi.alias(raw), values=clean,
        returned=len(clean), truncated=truncated, truncated_by_server=server_trunc,
        aoi_filter_verified=True, aoi=_aoi_summary(prep, enc) if prep else None,
        absence_note=ABSENCE_NOTE if not clean else None, meta=call.meta(),
    )


def finalize_values(data: dict[str, Any]) -> None:
    data["returned"] = len(data.get("values") or [])


# ---------------------------------------------------------------------------------------------
# layer selection (identify_point, summarize_area)
# ---------------------------------------------------------------------------------------------
def select_layers(cat: Catalog, layers: list[int | str] | None, category: str | None, max_layers: int,
                  tool: str) -> list[LayerRecord]:
    if layers and category:
        raise EnviroDataError("invalid_input", "give either layers or category, not both")
    if not layers and not category:
        raise EnviroDataError("invalid_input", "give layers (a list of layer ids or names) or a category")
    if category:
        if category not in CATEGORIES:
            raise EnviroDataError("invalid_input", "unknown category")
        recs = [r for r in cat.layers if r.category == category and not r.hidden]
        if len(recs) > max_layers:
            raise EnviroDataError(
                "too_large",
                f"category has {len(recs)} layers; {tool} takes at most {max_layers}",
                hint="choose specific layers from the list with the layers argument",
                details={"category_layers": [{"id": r.id, "title": r.title} for r in recs][:150]},
            )
        return recs
    assert layers is not None
    if len(layers) > max_layers:
        raise EnviroDataError("too_large", f"{tool} takes at most {max_layers} layers")
    out: list[LayerRecord] = []
    for ref in layers:
        rec = cat.resolve(ref)
        require_queryable(rec)
        if rec not in out:
            out.append(rec)
    return out


# ---------------------------------------------------------------------------------------------
# identify_point
# ---------------------------------------------------------------------------------------------
async def identify_point_impl(
    state: AppState, call: CallContext, *, lon: float, lat: float, layers: list[int | str] | None,
    category: str | None, buffer_ft: float, max_per_layer: int, progress: Progress | None = None,
) -> IdentifyPointResult:
    reject_swapped([(lon, lat)])
    check_lonlat(lon, lat)
    w = outside_nm_warning((lon, lat, lon, lat))
    if w:
        call.warn(w)
    cat = await state.get_catalog(call, progress)
    recs = select_layers(cat, layers, category, IDENTIFY_MAX_LAYERS, "identify_point")
    if category:
        for cw in state.catalog.category_warnings:
            call.warn(cw)
    call.budget.check_estimate(1, what="identify_point")
    body = {"lon": lon, "lat": lat, "buffer_meters": round(buffer_ft * FT_TO_M, 2),
            "layers": [r.name for r in recs]}
    method = "identify"
    by_table: dict[str, tuple[list[dict[str, Any]], str]] = {}
    counts: dict[str, int] = {}
    failed: list[str] = []
    try:
        payload = await state.client.post_json(IDENTIFY, body)
        results = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(results, dict):
            raise EnviroDataError("upstream_error", "identify response has no results object",
                                  endpoint_template=IDENTIFY)
        call.mark_retrieved()
        for table, props in results.items():
            if isinstance(props, list):
                by_table[str(table)] = ([sanitize_row(p, CAP_CELL) for p in props if isinstance(p, dict)], "raw")
    except EnviroDataError as err:
        if err.code not in ("upstream_error", "empty_response", "method_not_allowed", "not_found", "bad_request"):
            raise
        if call.budget.remaining() < len(recs):
            raise
        method = "fallback_bbox"
        call.warn("the identify endpoint failed; used a per-layer bbox query instead (features intersecting "
                  "the buffer's bounding box, slightly larger than the buffer)")
        circle = buffer_feet(Point(lon, lat), buffer_ft)
        minx, miny, maxx, maxy = circle.bounds
        for i, rec in enumerate(recs):
            await _progress(progress, i, len(recs), f"layer {i + 1} of {len(recs)}")
            try:
                payload = await state.client.get_json(
                    _attr_path(rec),
                    {"limit": max_per_layer + 1, "offset": 0, "bbox": f"{minx:.6f},{miny:.6f},{maxx:.6f},{maxy:.6f}"},
                )
                call.mark_retrieved()
                if not isinstance(payload, dict):
                    raise EnviroDataError("upstream_error", "attribute response is not an object",
                                          endpoint_template=ATTR)
                rfi = field_info_from_response(rec.name, payload)
                rows, keyed = _prepare_rows(_features(payload), rfi)
            except BudgetExhausted:
                call.warn("request budget reached; some layers were not checked")
                failed.extend(r.name for r in recs[i:] if r.name not in failed)
                break
            except EnviroDataError:
                # One failing layer does not abort the others; it is reported, never as "no hits".
                failed.append(rec.name)
                continue
            total = _as_int(payload.get("total_count"))
            if total is not None:
                counts[rec.name] = total
            if rows:
                by_table[rec.name] = (rows, keyed)
    if failed:
        call.warn("some layers could not be checked (see failed_layers); they are not counted as no hits")
    out: list[IdentifyLayerResult] = []
    no_hits: list[str] = []
    for rec in recs:
        call.add_provenance(rec, IDENTIFY if method == "identify" else ATTR)
        if rec.name in failed:
            continue
        hit = by_table.get(rec.name)
        if not hit or not hit[0]:
            no_hits.append(rec.name)
            continue
        clean, keyed = hit  # already sanitized exactly once
        # Fallback rows are capped by limit; the response's total_count is the real count.
        count = max(counts.get(rec.name, len(clean)), len(clean))
        out.append(IdentifyLayerResult(
            layer=LayerBrief(**layer_brief(rec)), count=count, features=clean[:max_per_layer],
            truncated=count > max_per_layer, keyed_by=keyed,  # type: ignore[arg-type]
        ))
    return IdentifyPointResult(
        point=[lon, lat], buffer_ft=buffer_ft, method=method,  # type: ignore[arg-type]
        results=out, no_hits=no_hits, failed_layers=failed,
        absence_note=ABSENCE_NOTE if no_hits else None, meta=call.meta(),
    )


def finalize_identify(data: dict[str, Any]) -> None:
    for r in data.get("results") or []:
        if len(r.get("features") or []) < r.get("count", 0):
            r["truncated"] = True


# ---------------------------------------------------------------------------------------------
# summarize_area
# ---------------------------------------------------------------------------------------------
async def _summarize_layer(
    state: AppState, call: CallContext, rec: LayerRecord, encs: list[EncodedAOI], base: dict[str, Any],
    rows_per_layer: int, progress: Progress | None, index: int, n_layers: int, reserve: int,
) -> tuple[SummaryLayer, bool]:
    """Count one layer in each AOI part (one request per part; the count comes with the rows).

    Returns the layer entry and whether a union count was skipped to save budget. A failing
    request becomes the layer's ``error``; ``BudgetExhausted`` propagates to the caller.
    """
    brief = LayerBrief(**layer_brief(rec))
    n = len(encs)
    totals: list[int | None] = []
    rows_out: list[dict[str, Any]] = []
    seen: set[Any] = set()
    keyed = "raw"
    try:
        for k, e in enumerate(encs):
            if n == 1:
                await _progress(progress, index, n_layers, f"layer {index + 1} of {n_layers}")
            else:
                await _progress(progress, index * n + k, n_layers * n,
                                f"layer {index + 1} of {n_layers}, part {k + 1} of {n}")
            payload = await state.client.get_json(_attr_path(rec), {**base, **e.params})
            call.mark_retrieved()
            if not isinstance(payload, dict):
                raise EnviroDataError("upstream_error", "attribute response is not an object",
                                      endpoint_template=ATTR)
            total = _as_int(payload.get("total_count"))
            if total is None and n > 1:
                raise EnviroDataError("upstream_error", "attribute response has no total_count",
                                      endpoint_template=ATTR)
            totals.append(total)
            rfi = field_info_from_response(rec.name, payload)
            if rows_per_layer and len(rows_out) < rows_per_layer:
                rows, keyed = _prepare_rows(_features(payload)[:rows_per_layer], rfi)
                cols = rfi.default_columns()
                if "id" in rfi.columns and "id" not in cols:  # as query_features: the de-duplication key
                    cols = ["id", *cols]
                for r in _project(rows, cols, rfi, keyed):
                    key = _row_key(r)
                    if len(rows_out) >= rows_per_layer or (key is not None and key in seen):
                        continue
                    if key is not None:
                        seen.add(key)
                    if n > 1:
                        r["aoi_part"] = k
                    rows_out.append(r)
    except BudgetExhausted:
        raise
    except EnviroDataError as err:
        return SummaryLayer(layer=brief, total_count=None,
                            error={"code": err.code, "message": err.message}), False  # type: ignore[arg-type]
    if n == 1:
        return SummaryLayer(layer=brief, total_count=totals[0], rows_keyed_by=keyed, rows=rows_out), False  # type: ignore[arg-type]
    counts = [t or 0 for t in totals]
    upper = sum(counts)
    nonzero = [i for i, t in enumerate(counts) if t > 0]
    total, exactness, skipped = upper, "exact", False
    if len(nonzero) > 1:
        exactness = "upper_bound"
        # Union counts only while the remaining layers' part requests stay within budget.
        if upper <= UNION_ID_CAP and call.budget.remaining() - reserve >= len(nonzero):
            got = await _union_count(state, call, _attr_path(rec), {}, encs, counts, nonzero)
            if got is not None:
                total, exact = got
                exactness = "exact" if exact else "approximate"
        else:
            skipped = upper <= UNION_ID_CAP
    return SummaryLayer(layer=brief, total_count=total, count_exactness=exactness,  # type: ignore[arg-type]
                        total_count_upper_bound=upper, total_count_by_part=counts, rows_keyed_by=keyed,  # type: ignore[arg-type]
                        rows=rows_out), skipped


async def summarize_area_impl(
    state: AppState, call: CallContext, *, aoi: Any, layers: list[int | str] | None, category: str | None,
    rows_per_layer: int, include_zero: bool, progress: Progress | None = None,
) -> SummarizeAreaResult:
    prep = await prepare_aoi_for(state, aoi)
    for w in prep.warnings:
        call.warn(w)
    cat = await state.get_catalog(call, progress)
    recs = select_layers(cat, layers, category, SUMMARIZE_MAX_LAYERS, "summarize_area")
    if category:
        for cw in state.catalog.category_warnings:
            call.warn(cw)
    n = prep.query_parts
    # One request per layer and AOI part (the count comes with the rows). Multi-part union
    # counts (ids_only) are extra and only made while the budget allows.
    call.budget.check_estimate(len(recs) * n, what="this screening")
    # Encode once against the longest path so every layer gets the same ring(s).
    longest = max((_attr_path(r) for r in recs), key=len)
    base = {"limit": max(1, rows_per_layer), "offset": 0}
    widest = {**base, "ids_only": 1, "limit": UNION_ID_CAP + 1} if prep.per_part else base
    encs = encode_parts(prep, path=longest, other_params=widest)
    enc = combine_encodings(encs)
    for w in enc.warnings:
        call.warn(w)
    out: list[SummaryLayer] = []
    zero: list[str] = []
    not_queried: list[str] = []
    skipped_union = False
    for i, rec in enumerate(recs):
        call.add_provenance(rec, ATTR)
        try:
            entry, skipped = await _summarize_layer(state, call, rec, encs, base, rows_per_layer, progress, i,
                                                    len(recs), reserve=(len(recs) - i - 1) * n)
        except BudgetExhausted:
            not_queried.extend(r.name for r in recs[i:])
            call.warn("request budget reached; some layers were not queried")
            break
        skipped_union = skipped_union or skipped
        if entry.error is None and entry.total_count == 0:
            zero.append(rec.name)
            if not include_zero:
                continue
        out.append(entry)
    if skipped_union:
        call.warn("some union counts over the AOI parts were skipped to stay within the request budget")
    if any(e.count_exactness != "exact" for e in out):
        call.warn("some layer counts are upper bounds or approximate for this multi-part AOI (see count_exactness "
                  "and total_count_by_part)")
    await _progress(progress, len(recs) * n, len(recs) * n, "done")
    return SummarizeAreaResult(
        aoi=_aoi_summary(prep, enc), layers=out, zero_count_layers=zero, not_queried=not_queried,
        truncated=bool(not_queried), absence_note=ABSENCE_NOTE if zero else None, meta=call.meta(),
    )


# ---------------------------------------------------------------------------------------------
# geocode_place
# ---------------------------------------------------------------------------------------------
def _num(v: Any) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, int | float):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v)
        except ValueError:
            return None
    return None


async def geocode_place_impl(
    state: AppState, call: CallContext, *, query: str, limit: int, feature_class: str | None,
    progress: Progress | None = None,
) -> GeocodeResult:
    q = query.strip()
    parsed = parse_coordinates(q)
    if parsed is None:
        # catalog_version belongs on every data result; the catalog build is outside the budget.
        # A gazetteer lookup does not depend on it, so a failed build only leaves the version empty.
        try:
            await state.get_catalog(call, progress)
        except EnviroDataError:
            call.warn("catalog unavailable; catalog_version is not set")
    else:
        state.note_catalog(call)
    if parsed is not None:
        call.mark_retrieved()
        w = outside_nm_warning((parsed.lon, parsed.lat, parsed.lon, parsed.lat))
        if w:
            call.warn(w)
        call.warn(f"coordinates parsed locally ({parsed.format}); {parsed.order}")
        return GeocodeResult(
            query=sanitize_text(q, 100) or "", results=[],
            parsed_coordinates=ParsedCoordinates(lon=round(parsed.lon, 7), lat=round(parsed.lat, 7),
                                                 format=parsed.format, order=parsed.order),  # type: ignore[arg-type]
            meta=call.meta(),
        )
    call.budget.check_estimate(1, what="geocode_place")
    payload = await state.client.get_json(PLACENAME, {"q": q})
    call.mark_retrieved()
    groups = payload.get("groups") if isinstance(payload, dict) else None
    if not isinstance(groups, list):
        raise EnviroDataError("upstream_error", "placename response has no groups", endpoint_template=PLACENAME)
    results: list[PlaceResult] = []
    fc = feature_class.strip().lower() if feature_class else None
    for g in groups:
        items = g.get("items") if isinstance(g, dict) else None
        for it in items or []:
            if not isinstance(it, dict):
                continue
            lon, lat = _num(it.get("lon")), _num(it.get("lat"))
            if lon is None or lat is None or not (-180 <= lon <= 180 and -90 <= lat <= 90):
                continue
            cls = sanitize_text(it.get("class") or (g.get("name") if isinstance(g, dict) else None), CAP_NAME)
            if fc and (cls or "").lower().find(fc) < 0:
                continue
            bbox = it.get("bbox")
            bb = None
            if isinstance(bbox, list) and len(bbox) == 4:
                nums = [_num(v) for v in bbox]
                if all(n is not None for n in nums):
                    bb = [float(n) for n in nums]  # type: ignore[arg-type]
            results.append(PlaceResult(
                name=sanitize_text(it.get("name"), CAP_NAME) or "", feature_class=cls,
                county=sanitize_text(it.get("county"), CAP_NAME), lon=lon, lat=lat, bbox=bb,
            ))
    if len(results) > limit:
        call.warn(f"{len(results)} places matched; showing the first {limit}")
    return GeocodeResult(query=sanitize_text(q, 100) or "", results=results[:limit], meta=call.meta(),
                         truncated=len(results) > limit, absence_note=ABSENCE_NOTE if not results else None)


# ---------------------------------------------------------------------------------------------
# download_layer (link mode here; save mode in tools/download.py)
# ---------------------------------------------------------------------------------------------
DOWNLOAD_NOTE = (
    "Opening this link makes the site generate the whole statewide layer file. The file is for the "
    "user's own use and must not be redistributed; refer data requests to the original data owner."
)


async def download_layer_impl(
    state: AppState, call: CallContext, *, layer: int | str, format: str, mode: str, max_mb: int | None,
    progress: Progress | None = None,
) -> DownloadLinkResult | DownloadSaveResult:
    if format not in DOWNLOAD_FORMATS:
        raise EnviroDataError("invalid_input", f"format must be one of {', '.join(DOWNLOAD_FORMATS)}")
    if mode not in ("link", "save"):
        raise EnviroDataError("invalid_input", "mode must be \"link\" or \"save\"")
    if max_mb is not None and not (1 <= max_mb <= state.settings.max_download_mb):
        raise EnviroDataError("invalid_input", f"max_mb must be between 1 and {state.settings.max_download_mb}",
                              details={"max_download_mb": state.settings.max_download_mb})
    cat = await state.get_catalog(call, progress)
    rec = cat.resolve(layer)
    if rec.hidden or rec.id is None:
        raise EnviroDataError("invalid_input", "only UI layers with a numeric id can be downloaded")
    if not rec.downloadable:
        raise EnviroDataError("download_blocked", "downloads are disabled for this layer by the site",
                              endpoint_template=DOWNLOAD)
    if mode == "save":
        # max_mb defaults to the configured ENVIRODATA_MAX_DOWNLOAD_MB (design §3.5, §9.1).
        return await save_layer(state, call, rec, format=format,
                                max_mb=max_mb if max_mb is not None else state.settings.max_download_mb,
                                progress=progress)
    url = state.client.url_for(f"/data/download/layer/{rec.id}", {"format": format})
    call.add_provenance(rec, DOWNLOAD)
    call.mark_retrieved()
    return DownloadLinkResult(layer=LayerBrief(**layer_brief(rec)), url=url, format=format,
                              downloadable=True, note=DOWNLOAD_NOTE, meta=call.meta())


# ---------------------------------------------------------------------------------------------
# get_saved_map
# ---------------------------------------------------------------------------------------------
def parse_uuid(text: str) -> str:
    s = text.strip()
    m = re.search(r"[?&]map=([0-9a-fA-F-]{36})(?:[&#]|$)", s)
    cand = m.group(1) if m else s
    if not _UUID_RE.fullmatch(cand):
        raise EnviroDataError("invalid_input", "not a saved-map UUID or share link")
    return cand.lower()


async def get_saved_map_impl(
    state: AppState, call: CallContext, *, uuid: str, progress: Progress | None = None,
) -> SavedMapResult:
    uid = parse_uuid(uuid)
    cat = await state.get_catalog(call, progress)
    call.budget.check_estimate(1, what="get_saved_map")
    path = f"/projects/api/saved-maps/by-uuid/{uid}"
    try:
        payload = await state.client.get_json(path)
    except EnviroDataError as err:
        # Design §9.1: anonymous first; if that is redirected to the login page (auth_required)
        # and an account is configured, the same GET is retried once with the session.
        if err.code != "auth_required" or state.session is None:
            raise
        payload = await state.require_session().get_json(path)
        call.warn(SAVED_MAP_SESSION_NOTE)
    call.mark_retrieved()
    if not isinstance(payload, dict):
        raise EnviroDataError("upstream_error", "saved-map response is not an object", endpoint_template=SAVED_MAP)
    st = payload.get("state")
    if isinstance(st, str):
        try:
            st = json.loads(st)
        except ValueError:
            st = None
    if not isinstance(st, dict):
        raise EnviroDataError("upstream_error", "saved-map response has no state", endpoint_template=SAVED_MAP)
    center = st.get("center_4326")
    c = None
    if isinstance(center, list) and len(center) == 2:
        lon, lat = _num(center[0]), _num(center[1])
        if lon is not None and lat is not None and -180 <= lon <= 180 and -90 <= lat <= 90:
            c = [lon, lat]
    zoom = _num(st.get("zoom"))
    basemap = sanitize_text(st.get("basemap"), 50) if isinstance(st.get("basemap"), str) else None
    visible: list[SavedMapLayer] = []
    hidden_count = 0
    for item in st.get("layers") or []:
        if not isinstance(item, dict):
            continue
        lid = _as_int(item.get("id"))
        if lid is None:
            continue
        if not item.get("visible"):
            hidden_count += 1
            continue
        rec = cat.by_id.get(lid)
        op = _num(item.get("opacity"))
        visible.append(SavedMapLayer(id=lid, name=rec.name if rec else None, title=rec.title if rec else None,
                                     opacity=op, in_catalog=rec is not None))
        if rec:
            call.add_provenance(rec, SAVED_MAP)
    # by-uuid returns {name, state} (observed, eval-auth §10); the name is user-written text (§2.4).
    untrusted = None
    if isinstance(payload.get("name"), str):
        untrusted = {"name": sanitize_text(payload["name"], CAP_NAME) or ""}
    return SavedMapResult(
        uuid=uid, center=c, zoom=zoom, basemap=basemap, visible_layers=visible, hidden_layer_count=hidden_count,
        share_url=f"{PRODUCTION_ORIGIN}/explore/?map={uid}", untrusted_text=untrusted, meta=call.meta(),
    )
