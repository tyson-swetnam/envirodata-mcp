"""Pydantic input and output models for the public tools (design §9).

Schemas are static: they never contain server strings and never change with configuration.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from .categories import CATEGORIES
from .geo.aoi import AOI  # noqa: F401 - re-exported for tool signatures
from .safety.disclaimer import CAVEAT
from .safety.provenance import Meta

# ---------------------------------------------------------------------------------------------
# Shared inputs
# ---------------------------------------------------------------------------------------------
LayerRef = Annotated[
    Annotated[int, Field(ge=1)] | Annotated[str, Field(min_length=1, max_length=120)],
    Field(description="numeric UI layer id, PostGIS table name, or exact layer title (case-insensitive)"),
]

Category = Literal[
    "Environmental Quality",  # keep in step with categories.CATEGORIES
    "Ecosystem Conservation and Restoration",
    "Wetlands, Forests, and Ecosystems",
    "Community Health",
    "Energy Development",
    "Reference",
]
assert Category.__args__ == CATEGORIES  # type: ignore[attr-defined]  # one static list

Operator = Literal[
    "equals", "notEquals", "contains", "notContains", "greaterThan", "greaterOrEqual", "lessThan",
    "lessOrEqual", "blank", "notBlank",
]
COMPARISON_OPERATORS = frozenset({"greaterThan", "greaterOrEqual", "lessThan", "lessOrEqual"})
NO_VALUE_OPERATORS = frozenset({"blank", "notBlank"})


class Filter(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field: str = Field(min_length=1, max_length=120,
                       description="raw column name or display alias (see get_layer_info); sent as the raw name")
    operator: Operator
    value: str | float | int | None = Field(
        None, description="required except for blank/notBlank; numeric for comparison operators"
    )


# ---------------------------------------------------------------------------------------------
# Output envelopes
# ---------------------------------------------------------------------------------------------
class DataResult(BaseModel):
    caveat: str = CAVEAT
    absence_note: str | None = None
    truncated: bool = False
    meta: Meta


class MetaResult(BaseModel):
    truncated: bool = False
    meta: Meta


class LayerBrief(BaseModel):
    id: int | None
    name: str
    title: str


class ErrorBody(BaseModel):
    code: str
    message: str
    retryable: bool
    hint: str


# ---- search_layers ---------------------------------------------------------------------------
class SearchHit(BaseModel):
    id: int | None
    name: str
    title: str
    category: str | None
    group_path: list[str]
    geometry_class: str
    downloadable: bool
    hidden: bool
    queryable: bool
    score: float
    snippet: str


class SearchLayersResult(MetaResult):
    total: int
    results: list[SearchHit]


# ---- get_layer_info --------------------------------------------------------------------------
class FieldOut(BaseModel):
    name: str
    alias: str | None = None


class UILegend(BaseModel):
    note: str
    style_type: str | None = None
    attribute: str | None = None
    classes: list[dict[str, Any]]
    classes_total: int


class LayerInfoResult(DataResult):
    id: int | None
    name: str
    title: str
    category: str | None
    group_path: list[str]
    geometry_class: str
    geometry_type: str | None
    srid: int | None
    unique_column: str | None
    downloadable: bool
    download_formats: list[str]
    blocked_reason: str | None = None
    hidden: bool
    queryable: bool
    description: str
    source_links: list[str]
    source_links_total: int
    inferred_agency: list[str]
    inferred_agency_note: str = "approximate, inferred from description text and links"
    volatile: bool
    cadence_note: str | None = None
    personal_data_note: str | None = None
    fields: list[FieldOut] | None = None
    default_fields: list[str] | None = None
    rows_keyed_by: Literal["raw", "alias"] | None = None
    feature_count: int | None = None
    ui_legend: UILegend | None = None


# ---- query_features ---------------------------------------------------------------------------
class AOISummary(BaseModel):
    model_config = ConfigDict(extra="allow")
    kind: str
    area_km2: float
    parts: int
    method: str = "single"
    superset: bool = False
    simplified: bool = False
    tolerance_m: float | None = None
    holes_dropped: int | None = None
    buffer_ft: float | None = None
    bounds: list[float] | None = None


class ColumnOut(BaseModel):
    name: str
    alias: str | None = None


class QueryFeaturesResult(DataResult):
    layer: LayerBrief
    total_count: int | None
    count_exactness: Literal["exact", "approximate", "upper_bound"] = "exact"
    returned_count: int
    offset: int
    next_offset: int | None
    rows_keyed_by: Literal["raw", "alias"]
    columns: list[ColumnOut]
    omitted_columns: list[str]
    rows: list[dict[str, Any]]
    aoi: AOISummary | None = None


# ---- get_field_values -------------------------------------------------------------------------
class FieldValuesResult(DataResult):
    layer: LayerBrief
    field: str
    alias: str | None
    values: list[Any]
    returned: int
    truncated_by_server: bool
    aoi_filter_verified: bool
    aoi: AOISummary | None = None


# ---- identify_point ---------------------------------------------------------------------------
class IdentifyLayerResult(BaseModel):
    layer: LayerBrief
    count: int
    features: list[dict[str, Any]]
    truncated: bool
    keyed_by: Literal["raw", "alias"] = "raw"


class IdentifyPointResult(DataResult):
    point: list[float]
    buffer_ft: float
    method: Literal["identify", "fallback_bbox"]
    results: list[IdentifyLayerResult]
    no_hits: list[str]
    failed_layers: list[str] = Field(default_factory=list, description="layers that could not be checked")


# ---- summarize_area ---------------------------------------------------------------------------
class LayerError(BaseModel):
    code: str
    message: str


class SummaryLayer(BaseModel):
    layer: LayerBrief
    total_count: int | None
    count_exactness: Literal["exact", "approximate", "upper_bound"] = "exact"
    rows_keyed_by: Literal["raw", "alias"] = "raw"
    rows: list[dict[str, Any]] = Field(default_factory=list)
    error: LayerError | None = None


class SummarizeAreaResult(DataResult):
    aoi: AOISummary
    layers: list[SummaryLayer]
    zero_count_layers: list[str]
    not_queried: list[str] = Field(default_factory=list)


# ---- geocode_place ----------------------------------------------------------------------------
class PlaceResult(BaseModel):
    name: str
    feature_class: str | None = Field(None, alias="class")
    county: str | None = None
    lon: float
    lat: float
    bbox: list[float] | None = None

    model_config = ConfigDict(populate_by_name=True)


class ParsedCoordinates(BaseModel):
    lon: float
    lat: float
    format: Literal["DD", "DDM", "DMS"]
    order: str


class GeocodeResult(DataResult):
    query: str
    results: list[PlaceResult]
    parsed_coordinates: ParsedCoordinates | None = None


# ---- download_layer ---------------------------------------------------------------------------
class DownloadLinkResult(DataResult):
    layer: LayerBrief
    url: str
    format: str
    downloadable: bool
    mode: Literal["link"] = "link"
    note: str


# ---- get_saved_map ----------------------------------------------------------------------------
class SavedMapLayer(BaseModel):
    id: int
    name: str | None
    title: str | None
    opacity: float | None = None
    in_catalog: bool


class SavedMapResult(DataResult):
    uuid: str
    center: list[float] | None
    zoom: float | None
    basemap: str | None
    visible_layers: list[SavedMapLayer]
    hidden_layer_count: int
    share_url: str
    untrusted_text: dict[str, str] | None = None
