"""``render_map`` (M1b; design §9.1 render_map, §10.1): one WMS 1.3.0 GetMap per layer,
composited locally with Pillow (``render.py``), plus the optional server legend images.

The map PNG and legends go back as MCP ``ImageContent`` items appended to the result (see
``run_tool(images=...)``); the structured result describes them. No UI legend text is attached.
GetMap failures fail the call (a map silently missing a layer would mislead); legend failures
are reported per legend and do not.
"""

from __future__ import annotations

import base64
from typing import Any

from mcp_types import ImageContent

from .. import render as R
from ..catalog.store import LayerRecord
from ..client.errors import EnviroDataError
from ..models import AOISummary, LayerBrief, LayerError, RenderedLayer, RenderMapResult, ServerLegend
from ..safety.disclaimer import ABSENCE_NOTE
from ..safety.provenance import CallContext
from .common import AppState, Progress, layer_brief, require_queryable
from .public import _progress, prepare_aoi_for

PALETTE_WARNING = "the map image was reduced to a 256-colour palette to fit the image size cap"
WIDENED_WARNING = (
    "the map extent was widened around the AOI so the image keeps a true aspect ratio within 64–2048 px"
)
LEGEND_BYTES_WARNING = "some legend images were left out to keep the returned images within the size cap"


def _resolve_layers(cat: Any, layers: list[int | str]) -> list[LayerRecord]:
    if not layers:
        raise EnviroDataError("invalid_input", "give 1 to 5 layers")
    if len(layers) > R.MAX_LAYERS:
        raise EnviroDataError("too_large", f"render_map takes at most {R.MAX_LAYERS} layers")
    out: list[LayerRecord] = []
    for ref in layers:
        rec = cat.resolve(ref)
        require_queryable(rec)
        if rec.hidden:
            raise EnviroDataError("invalid_input", "hidden tables have no map service; render_map takes web map layers",
                                  hint="use query_features for hidden tables")
        if rec not in out:
            out.append(rec)
    return out


def _aoi_summary(prep: Any) -> AOISummary:
    """The AOI only sets the extent and the outline here, so the query method does not apply."""
    d = prep.summary()
    d.pop("may_repeat_across_parts", None)
    d["method"] = "extent"
    d["superset"] = False
    return AOISummary(**d)


def _image(data: bytes) -> ImageContent:
    return ImageContent(type="image", data=base64.b64encode(data).decode("ascii"), mime_type="image/png")


async def _legend(state: AppState, rec: LayerRecord) -> tuple[ServerLegend, bytes | None]:
    path = f"/ogc/wms/{rec.name}"
    note = R.INVISIBLE_LEGEND_NOTE if rec.name in R.INVISIBLE_LAYERS else None
    try:
        raw = await state.client.request("GET", path, params=R.legend_params(rec.name), expect="image")
        img = R.decode_png(raw or b"", max_pixels=R.MAX_LEGEND_DECODE_PIXELS, what="legend image")
    except EnviroDataError as err:  # the legend is optional: report it and keep the map
        return ServerLegend(layer=rec.name, note=note, error=LayerError(code=err.code, message=err.message)), None
    ow, oh = img.size
    capped, truncated = R.cap_legend(img)
    data = R.encode_png(capped)
    return ServerLegend(layer=rec.name, width=capped.size[0], height=capped.size[1], original_width=ow,
                        original_height=oh, legend_truncated=truncated, note=note), data


async def render_map_impl(
    state: AppState, call: CallContext, *, layers: list[int | str], aoi: Any, width: int = R.DEFAULT_WIDTH,
    draw_aoi: bool = True, include_server_legend: bool = False, progress: Progress | None = None,
    images: list[ImageContent] | None = None,
) -> RenderMapResult:
    if not (R.MIN_PX <= width <= R.MAX_PX):
        raise EnviroDataError("invalid_input", f"width must be between {R.MIN_PX} and {R.MAX_PX} pixels")
    prep = await prepare_aoi_for(state, aoi, max_area_km2=R.MAX_RENDER_AOI_KM2, area_cap_for="maps")
    for w in prep.warnings:
        if "convex hull" not in w:  # the hull shortcut is about queries, not about drawing
            call.warn(w)
    frame = R.map_frame(prep.geometry.bounds, width)
    if frame.widened:
        call.warn(WIDENED_WARNING)
    cat = await state.get_catalog(call, progress)
    recs = _resolve_layers(cat, layers)
    per_layer = 1 + (1 if include_server_legend else 0)
    total = len(recs) * per_layer
    call.budget.check_estimate(total, what="this map")

    size = (frame.width, frame.height)
    drawn: list[Any] = []
    out_layers: list[RenderedLayer] = []
    invisible: list[str] = []
    blank: list[str] = []
    for i, rec in enumerate(recs):
        # Progress counts requests in the order they are sent (it must only increase): the maps
        # are 0..L-1, the legends L..2L-1.
        await _progress(progress, i, total, f"layer {i + 1} of {len(recs)}")
        call.add_provenance(rec, R.WMS)
        raw = await state.client.request("GET", f"/ogc/wms/{rec.name}", params=R.getmap_params(rec.name, frame),
                                         expect="image")
        img = R.decode_png(raw or b"", expected_size=size)
        status = "drawn"
        if rec.name in R.INVISIBLE_LAYERS:
            status = "invisible"
            invisible.append(rec.name)
        elif R.is_blank(img):
            status = "no_visible_features"
            blank.append(rec.name)
        drawn.append(img)
        out_layers.append(RenderedLayer(layer=LayerBrief(**layer_brief(rec)), position=i, status=status))  # type: ignore[arg-type]
    call.mark_retrieved()

    canvas = R.composite(drawn, size)
    if draw_aoi:
        R.draw_outline(canvas, prep.geometry, frame.bbox)
    map_png, reduced = R.encode_map(canvas)
    if reduced:
        call.warn(PALETTE_WARNING)
    pngs = [map_png]

    legends: list[ServerLegend] | None = None
    if include_server_legend:
        legends = []
        used = len(map_png)
        omitted = False
        for i, rec in enumerate(recs):
            await _progress(progress, len(recs) + i, total, f"legend {i + 1} of {len(recs)}")
            entry, data = await _legend(state, rec)
            if data is not None:
                if used + len(data) <= R.MAX_IMAGE_BYTES:
                    entry.image_index = len(pngs)
                    pngs.append(data)
                    used += len(data)
                else:
                    omitted = True
                    entry.note = ((entry.note + "; ") if entry.note else "") + "left out: image size cap reached"
            legends.append(entry)
        if omitted:
            call.warn(LEGEND_BYTES_WARNING)
        if any(e.error is not None for e in legends):
            call.warn("some server legend images could not be retrieved (see legends[].error)")
    await _progress(progress, total, total, "done")

    if images is not None:
        images.extend(_image(p) for p in pngs)
    return RenderMapResult(
        bbox=list(frame.bbox), width=frame.width, height=frame.height, aoi=_aoi_summary(prep), layers=out_layers,
        invisible_layers=invisible, invisible_note=R.INVISIBLE_NOTE if invisible else None,
        no_visible_features=blank, no_visible_features_note=R.NO_VISIBLE_NOTE if blank else None,
        legends=legends, image_bytes=sum(len(p) for p in pngs), image_note=R.IMAGE_NOTE,
        absence_note=ABSENCE_NOTE if blank else None, meta=call.meta(),
    )
