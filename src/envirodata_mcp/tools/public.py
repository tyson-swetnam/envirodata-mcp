"""Public, read-only tool implementations (M1a; design §9.1).

Each ``*_impl`` takes the app state, the per-call context and validated arguments, and
returns a Pydantic result model. ``server.py`` wraps them as MCP tools.
"""

from __future__ import annotations

import json
import re
from typing import Any

from shapely.geometry import Point

from .. import PRODUCTION_ORIGIN
from ..catalog.fields import INTERNAL_COLUMNS, FieldInfo, field_info_from_response
from ..catalog.legend import build_legend
from ..catalog.search import search
from ..catalog.store import Catalog, LayerRecord
from ..client.errors import BudgetExhausted, EnviroDataError
from ..client.http import request_line_length
from ..geo.aoi import PreparedAOI, prepare_aoi
from ..geo.axis import check_lonlat, outside_nm_warning, reject_swapped
from ..geo.buffer import FT_TO_M, buffer_feet
from ..geo.coords import parse_coordinates
from ..geo.encode import REQUEST_LINE_BUDGET, EncodedAOI, encode_for_attributes
from ..models import (
    CATEGORIES,
    COMPARISON_OPERATORS,
    NO_VALUE_OPERATORS,
    AOISummary,
    DownloadLinkResult,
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
from .common import AppState, Progress, layer_brief, require_queryable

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
        d["superset"] = enc.superset
        d["simplified"] = enc.simplified
        d["tolerance_m"] = enc.tolerance_m
        d["holes_dropped"] = enc.holes_dropped or None
    return AOISummary(**d)


def _attr_path(rec: LayerRecord) -> str:
    return f"/ogc/attributes/{rec.name}"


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
async def query_features_impl(
    state: AppState, call: CallContext, *, layer: int | str, aoi: Any, filters: list[Filter] | None,
    logic: str, fields: list[str] | None, order_by: str | None, order_dir: str, limit: int, offset: int,
    geometry: str, progress: Progress | None = None,
) -> QueryFeaturesResult:
    # ---- validation that needs no I/O -------------------------------------------------------
    if geometry != "none":
        raise EnviroDataError("invalid_input", "geometry output arrives in M1b; use geometry=\"none\"",
                              hint="omit geometry, or use download_layer for full geometry")
    if fields is not None and len(fields) > MAX_FIELDS:
        raise EnviroDataError("invalid_input", f"at most {MAX_FIELDS} fields may be requested")
    flt = validate_filter_values(filters or [])
    prep = prepare_aoi(aoi, max_area_km2=state.settings.max_query_aoi_km2) if aoi is not None else None
    if prep:
        for w in prep.warnings:
            call.warn(w)

    cat = await state.get_catalog(call, progress)
    rec = cat.resolve(layer)
    require_queryable(rec)

    needs_fields = bool(flt or fields or order_by)
    fi_cached = state.fields.cached(rec.name)
    probe = needs_fields and fi_cached is None
    call.budget.check_estimate(1 + (1 if probe else 0), what="this query")

    fi: FieldInfo | None = fi_cached
    if probe:
        fi = await state.fields.get(rec.name)
    resolved: list[tuple[str, str, Any]] = []
    sel_raw: list[str] | None = None
    order_raw: str | None = None
    if needs_fields:
        assert fi is not None
        for name, op, val in flt:
            raw = fi.resolve(name)
            if raw is None:
                raise _unknown_field(name, fi, "filter field")
            resolved.append((raw, op, val))
        if fields:
            sel_raw = []
            for name in fields:
                raw = fi.resolve(name)
                if raw is None:
                    raise _unknown_field(name, fi)
                if raw not in sel_raw:
                    sel_raw.append(raw)
        if order_by:
            order_raw = fi.resolve(order_by)
            if order_raw is None:
                raise _unknown_field(order_by, fi, "order_by field")

    params: dict[str, Any] = {"limit": max(1, limit), "offset": offset}
    if resolved:
        params["filters"] = serialize_filters(resolved, logic)
    if order_raw:
        params["order_by"] = order_raw
        params["order_dir"] = order_dir
    enc = None
    path = _attr_path(rec)
    check_request_line(path, params)  # filters alone must fit (no AOI hint when there is no AOI)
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
        rows=rows,
        aoi=_aoi_summary(prep, enc) if prep else None,
        absence_note=ABSENCE_NOTE if total == 0 else None,
        meta=call.meta(),
    )
    return result


def finalize_query(data: dict[str, Any]) -> None:
    rows = data.get("rows") or []
    data["returned_count"] = len(rows)
    total = data.get("total_count")
    off = data.get("offset") or 0
    if isinstance(total, int) and off + len(rows) < total:
        data["next_offset"] = off + len(rows)


# ---------------------------------------------------------------------------------------------
# get_field_values
# ---------------------------------------------------------------------------------------------
async def get_field_values_impl(
    state: AppState, call: CallContext, *, layer: int | str, field: str, aoi: Any, limit: int,
    progress: Progress | None = None,
) -> FieldValuesResult:
    prep = prepare_aoi(aoi, max_area_km2=state.settings.max_query_aoi_km2) if aoi is not None else None
    if prep:
        for w in prep.warnings:
            call.warn(w)
    cat = await state.get_catalog(call, progress)
    rec = cat.resolve(layer)
    require_queryable(rec)
    probe = state.fields.cached(rec.name) is None
    call.budget.check_estimate(1 + (1 if probe else 0), what="this lookup")
    fi = await state.fields.get(rec.name)
    raw = fi.resolve(field)
    if raw is None:
        raise _unknown_field(field, fi)
    path = f"/ogc/attributes/{rec.name}/values"
    params: dict[str, Any] = {"field": raw}
    check_request_line(path, params, hint="the field name is too long for a URL")
    enc = None
    if prep is not None:
        enc = encode_for_attributes(prep, path=path, other_params=params)
        for w in enc.warnings:
            call.warn(w)
        params.update(enc.params)
    payload = await state.client.get_json(path, params)
    call.mark_retrieved()
    call.add_provenance(rec, VALUES)
    server_trunc = False
    if isinstance(payload, dict):
        values = payload.get("values")
        server_trunc = bool(payload.get("truncated"))
    else:
        values = payload
    if not isinstance(values, list):
        raise EnviroDataError("upstream_error", "values response has no value list", endpoint_template=VALUES)
    clean = [sanitize_cell(v, CAP_CELL) for v in values]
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
async def summarize_area_impl(
    state: AppState, call: CallContext, *, aoi: Any, layers: list[int | str] | None, category: str | None,
    rows_per_layer: int, include_zero: bool, progress: Progress | None = None,
) -> SummarizeAreaResult:
    prep = prepare_aoi(aoi, max_area_km2=state.settings.max_query_aoi_km2)
    for w in prep.warnings:
        call.warn(w)
    cat = await state.get_catalog(call, progress)
    recs = select_layers(cat, layers, category, SUMMARIZE_MAX_LAYERS, "summarize_area")
    if category:
        for cw in state.catalog.category_warnings:
            call.warn(cw)
    # Single-part AOI: one request per layer (the count comes with the rows).
    call.budget.check_estimate(len(recs) * prep.parts, what="this screening")
    # Encode once against the longest path so every layer gets the same ring.
    longest = max((_attr_path(r) for r in recs), key=len)
    base = {"limit": max(1, rows_per_layer), "offset": 0}
    enc = encode_for_attributes(prep, path=longest, other_params=base)
    for w in enc.warnings:
        call.warn(w)
    out: list[SummaryLayer] = []
    zero: list[str] = []
    not_queried: list[str] = []
    for i, rec in enumerate(recs):
        await _progress(progress, i, len(recs), f"layer {i + 1} of {len(recs)}")
        call.add_provenance(rec, ATTR)
        try:
            payload = await state.client.get_json(_attr_path(rec), {**base, **enc.params})
        except BudgetExhausted:
            not_queried.extend(r.name for r in recs[i:])
            call.warn("request budget reached; some layers were not queried")
            break
        except EnviroDataError as err:
            out.append(SummaryLayer(layer=LayerBrief(**layer_brief(rec)), total_count=None,
                                    error={"code": err.code, "message": err.message}))  # type: ignore[arg-type]
            continue
        call.mark_retrieved()
        try:
            if not isinstance(payload, dict):
                raise EnviroDataError("upstream_error", "attribute response is not an object",
                                      endpoint_template=ATTR)
            total = _as_int(payload.get("total_count"))
            rfi = field_info_from_response(rec.name, payload)
            rows, keyed = _prepare_rows(_features(payload)[:rows_per_layer] if rows_per_layer else [], rfi)
            rows = _project(rows, rfi.default_columns(), rfi, keyed)
        except EnviroDataError as err:
            out.append(SummaryLayer(layer=LayerBrief(**layer_brief(rec)), total_count=None,
                                    error={"code": err.code, "message": err.message}))  # type: ignore[arg-type]
            continue
        if total == 0:
            zero.append(rec.name)
            if not include_zero:
                continue
        out.append(SummaryLayer(layer=LayerBrief(**layer_brief(rec)), total_count=total,
                                rows_keyed_by=keyed, rows=rows))  # type: ignore[arg-type]
    await _progress(progress, len(recs), len(recs), "done")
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
# download_layer (link mode)
# ---------------------------------------------------------------------------------------------
DOWNLOAD_NOTE = (
    "Opening this link makes the site generate the whole statewide layer file. The file is for the "
    "user's own use and must not be redistributed; refer data requests to the original data owner."
)


async def download_layer_impl(
    state: AppState, call: CallContext, *, layer: int | str, format: str, mode: str, max_mb: int | None,
    progress: Progress | None = None,
) -> DownloadLinkResult:
    if mode == "save":
        raise EnviroDataError("invalid_input", "save mode arrives in M1b", hint="use mode=\"link\"")
    if max_mb is not None and not (1 <= max_mb <= state.settings.max_download_mb):
        raise EnviroDataError("invalid_input", f"max_mb must be between 1 and {state.settings.max_download_mb}")
    cat = await state.get_catalog(call, progress)
    rec = cat.resolve(layer)
    if rec.hidden or rec.id is None:
        raise EnviroDataError("invalid_input", "only UI layers with a numeric id can be downloaded")
    if not rec.downloadable:
        raise EnviroDataError("download_blocked", "downloads are disabled for this layer by the site",
                              endpoint_template=DOWNLOAD)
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
    payload = await state.client.get_json(f"/projects/api/saved-maps/by-uuid/{uid}")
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
    untrusted = None
    if isinstance(payload.get("name"), str):
        untrusted = {"name": sanitize_text(payload["name"], CAP_NAME) or ""}
    return SavedMapResult(
        uuid=uid, center=c, zoom=zoom, basemap=basemap, visible_layers=visible, hidden_layer_count=hidden_count,
        share_url=f"{PRODUCTION_ORIGIN}/explore/?map={uid}", untrusted_text=untrusted, meta=call.meta(),
    )
