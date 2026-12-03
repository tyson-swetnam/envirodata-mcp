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
    may_repeat_across_parts: bool | None = Field(
        None, description="per-part queries: a feature in two parts can appear once for each part")
    buffer_ft: float | None = None
    bounds: list[float] | None = None


class ColumnOut(BaseModel):
    name: str
    alias: str | None = None


class GeometryInfo(BaseModel):
    """How geometry was returned (design §9.1 "Geometry modes")."""

    requested: Literal["summary", "full"]
    returned: Literal["summary", "full"] = Field(
        description="\"summary\" when full geometry did not fit the vertex budget (see meta.warnings)")
    crs: str = "EPSG:4326, lon/lat"
    vertex_count: int = Field(description="vertices in the returned page (full: after simplification)")
    vertex_budget: int | None = Field(None, description="full: the page's vertex budget")
    simplified: bool = False
    tolerance_m: float | None = Field(None, description="full: simplification tolerance in metres")
    decimals: int | None = Field(None, description="full: coordinate decimals")
    missing: int = Field(0, description="rows without a geometry (geometry null)")
    summary_note: str = (
        "geometry_summary: bbox [minLon,minLat,maxLon,maxLat] rounded outward to 5 decimals; area_km2 is geodesic "
        "(WGS84) for polygons and null for points and lines; vertex_count counts the site's coordinate positions"
    )


class FeatureCollectionOut(BaseModel):
    type: Literal["FeatureCollection"] = "FeatureCollection"
    features: list[dict[str, Any]] = Field(
        description="GeoJSON Features: id, properties (the projected row) and geometry (lon/lat, or null)")


class QueryFeaturesResult(DataResult):
    layer: LayerBrief
    total_count: int | None
    count_exactness: Literal["exact", "approximate", "upper_bound"] = "exact"
    total_count_upper_bound: int | None = Field(None, description="multi-part AOIs: sum of the per-part counts")
    total_count_by_part: list[int] | None = Field(None, description="multi-part AOIs: exact count in each part")
    returned_count: int
    offset: int | None
    next_offset: int | None
    cursor: str | None = Field(None, description="multi-part AOIs: the cursor of this page")
    next_cursor: str | None = Field(None, description="multi-part AOIs: pass as cursor for the next page")
    rows_keyed_by: Literal["raw", "alias"]
    columns: list[ColumnOut]
    omitted_columns: list[str]
    rows: list[dict[str, Any]] = Field(
        description="the page's rows; empty when geometry=\"full\" returns features. With geometry=\"summary\" "
                    "each row has geometry_summary {bbox, area_km2, vertex_count} or null")
    geometry_mode: Literal["none", "summary", "full"] = "none"
    features: FeatureCollectionOut | None = Field(
        None, description="geometry=\"full\": the page as a GeoJSON FeatureCollection")
    geometry_info: GeometryInfo | None = None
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
    total_count_upper_bound: int | None = None
    total_count_by_part: list[int] | None = None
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
DownloadFormat = Literal["geojson", "gpkg", "kml", "shp"]


class DownloadLinkResult(DataResult):
    layer: LayerBrief
    url: str
    format: str
    downloadable: bool
    mode: Literal["link"] = "link"
    note: str


class DownloadSaveResult(DataResult):
    layer: LayerBrief
    format: str
    mode: Literal["save"] = "save"
    path: str = Field(description="absolute path of the saved file in the download folder")
    bytes: int
    sha256: str
    content_type: str
    provenance_sidecar: str = Field(description="absolute path of the <file>.provenance.json sidecar")
    note: str


class DownloadLayerResult(DataResult):
    """The download_layer output schema: one envelope for both modes (fields per mode below)."""

    layer: LayerBrief
    format: str
    mode: Literal["link", "save"]
    note: str
    # mode="link"
    url: str | None = Field(None, description="mode=\"link\": the official download URL")
    downloadable: bool | None = Field(None, description="mode=\"link\"")
    # mode="save"
    path: str | None = Field(None, description="mode=\"save\": absolute path of the saved file")
    bytes: int | None = Field(None, description="mode=\"save\": file size")
    sha256: str | None = Field(None, description="mode=\"save\": SHA-256 of the file, hex")
    content_type: str | None = Field(None, description="mode=\"save\": the site's Content-Type")
    provenance_sidecar: str | None = Field(
        None, description="mode=\"save\": path of the <file>.provenance.json sidecar")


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


# ---- render_map --------------------------------------------------------------------------------
class RenderedLayer(BaseModel):
    layer: LayerBrief
    position: int = Field(description="drawing order: 0 is the bottom layer (the first one given)")
    status: Literal["drawn", "invisible", "no_visible_features"] = Field(
        description="invisible: 0 opacity in the server's default style; no_visible_features: the layer's image "
                    "was fully transparent (empty view or unstyled)")


class ServerLegend(BaseModel):
    layer: str = Field(description="table name")
    image_index: int | None = Field(
        None, description="position among the result's images (0 is the map); null when not returned")
    width: int | None = None
    height: int | None = None
    original_width: int | None = None
    original_height: int | None = None
    legend_truncated: bool = Field(False, description="the server's legend image was cropped to the size cap")
    note: str | None = None
    error: LayerError | None = None


class RenderMapResult(DataResult):
    bbox: list[float] = Field(
        description="[minLon,minLat,maxLon,maxLat] of the map image: the AOI bounds plus 5% padding")
    crs: str = "EPSG:4326, lon/lat"
    width: int
    height: int
    aoi: AOISummary
    layers: list[RenderedLayer]
    invisible_layers: list[str] = Field(description="layers drawn with 0 opacity by the server's default style")
    invisible_note: str | None = None
    no_visible_features: list[str] = Field(description="other layers whose image was fully transparent")
    no_visible_features_note: str | None = None
    legends: list[ServerLegend] | None = Field(
        None, description="include_server_legend=true: the server's legend images, returned as extra images")
    image_bytes: int = Field(description="total PNG bytes of the returned images (before base64)")
    image_note: str
