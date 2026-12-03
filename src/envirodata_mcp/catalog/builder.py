"""Catalog builder (metadata only), ported from ``scripts/build_catalog.py`` (design §3.3).

Sources (9 public GETs): ``/explore/`` (layer tree, styles, descriptions), ``/ogc/layers``
(geometry, SRID, unique column, hidden tables), ``/data/x?group_id={root}`` for each of the
6 root groups (downloadability) and ``/`` (the ``main.css?v=<mtime>`` deploy token).

The parsing and assembly functions are pure, so the sync CLI script and the async server
share them. New work beyond the straight port: HTMLParser text extraction + sanitize_text,
hidden-table metadata, version token, geometry_class overrides, group layer_ids,
inferred_agency, volatile/cadence notes and personal_data_note.
"""

from __future__ import annotations

import html
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urlsplit

from .. import PRODUCTION_ORIGIN
from ..safety.sanitize import CAP_NAME, sanitize_text

CATALOG_SCHEMA_VERSION = 2
# Full description text is kept in the catalog; tools cap it at 2,000 on output.
DESCRIPTION_STORE_CAP = 20_000

# geometry_class override table (eval §3.1): the WBD HUC layers report GEOMETRY.
GEOMETRY_CLASS_OVERRIDES: dict[int, str] = {281: "polygon", 285: "polygon", 286: "polygon",
                                            287: "polygon", 288: "polygon", 289: "polygon"}
_GEOM_MAP = {
    "POINT": "point", "MULTIPOINT": "point",
    "LINESTRING": "line", "MULTILINESTRING": "line",
    "POLYGON": "polygon", "MULTIPOLYGON": "polygon",
}

# Volatile layers (eval §7, design §2.1). Cadence of the site's own refresh is unknown.
VOLATILE: dict[int, str] = {
    332: "AirNow observations: stated cadence hourly and preliminary; the site's own refresh cadence is "
         "unknown. Treat values as a snapshot at retrieved_at.",
    275: "NIFC incidents: stated as near real-time, last 7 days; the site's own refresh cadence is unknown. "
         "Treat as a snapshot at retrieved_at.",
    276: "NIFC perimeters: stated as updated frequently during active fire events; the site's own refresh "
         "cadence is unknown. Treat as a snapshot at retrieved_at.",
}

# Code-owned list of layers known or likely to contain names/addresses of private
# individuals (design §2.3; reviewed in M1a). Keyed by table name.
PERSONAL_DATA_NOTE = (
    "This layer may contain names or addresses of private individuals. Use rows only as far as the "
    "answer needs; do not copy them into logs or shared documents."
)
PERSONAL_DATA_TABLES: frozenset[str] = frozenset(
    {
        "ose_conveyances_conveyances",
        "nm_ownership_2021",
        "ground_water_discharge_permits_ground_water_discharge_permits",
        "dairies_dairies",
    }
)

# Hidden OGC tables that are never exposed (test data, or no geometry).
NEVER_EXPOSED: frozenset[str] = frozenset({"pointtest", "polytest", "harvested_layers"})

# Approximate agency inference over description text and source links (eval §3.3).
AGENCY_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("NMED", ("env.nm.gov", "nmenv.state.nm.us", "new mexico environment department", "nmed")),
    ("EMNRD", ("emnrd", "oil conservation division", "energy, minerals and natural resources")),
    ("NM State Land Office", ("nmstatelands.org", "state land office")),
    ("NM Office of the State Engineer", ("ose.nm.gov", "ose.state.nm.us", "state engineer")),
    ("NMDOH", ("nmhealth.org", "department of health", "nmtracking")),
    ("NMDGF", ("wildlife.state.nm.us", "game and fish")),
    ("NHNM", ("nhnm.unm.edu", "natural heritage new mexico")),
    ("EDAC", ("edac.unm.edu", "earth data analysis center")),
    ("NMBGMR", ("geoinfo.nmt.edu", "bureau of geology")),
    ("NMFWRI", ("nmfwri", "forest and watershed restoration institute")),
    ("US EPA", ("epa.gov", "environmental protection agency", "airnow")),
    ("USGS", ("usgs.gov", "u.s. geological survey", "geological survey")),
    ("USFWS", ("fws.gov", "fish and wildlife service")),
    ("USDA Forest Service", ("fs.usda.gov", "fs.fed.us", "forest service")),
    ("USDA NRCS", ("nrcs.usda.gov", "natural resources conservation service")),
    ("BLM", ("blm.gov", "bureau of land management")),
    ("NIFC", ("nifc.gov", "national interagency fire center")),
    ("US Census Bureau", ("census.gov",)),
    ("CDC", ("cdc.gov", "centers for disease control")),
    ("FEMA", ("fema.gov",)),
    ("NPS", ("nps.gov", "national park service")),
)

_LINK_RE = re.compile(r"https?://[^\s\"'<>)]+")
_VERSION_RE = re.compile(r"main\.css\?v=([0-9A-Za-z._-]{1,64})")
_DATA_LAYER_RE = re.compile(r"data-layer='([^']*)'|data-layer=\"([^\"]*)\"")


class ExploreParser(HTMLParser):
    """Walks the /explore/ layer tree, tracking nested div.layer-group[data-group-id]."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.div_stack: list[int | None] = []
        self.group_names: dict[int, str] = {}
        self.group_parent: dict[int, int | None] = {}
        self.pending_group_name: int | None = None
        self.in_header_span = False
        self.layers: dict[int, dict[str, Any]] = {}
        self.descriptions: dict[int, str] = {}
        self.warnings: list[str] = []

    def current_groups(self) -> list[int]:
        return [g for g in self.div_stack if g is not None]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = dict(attrs)
        cls = (a.get("class") or "").split()
        if tag == "div":
            gid = None
            if "layer-group" in cls and (a.get("data-group-id") or "").isdigit():
                gid = int(a["data-group-id"] or 0)
                parents = self.current_groups()
                self.group_parent[gid] = parents[-1] if parents else None
                self.pending_group_name = gid
            self.div_stack.append(gid)
        elif tag == "span" and self.pending_group_name is not None and not cls:
            self.in_header_span = True
        elif tag == "input" and "data-layer-checkbox" in cls:
            raw_id = a.get("data-layer-id") or ""
            if not raw_id.isdigit():
                self.warnings.append("layer checkbox without a numeric id skipped")
                return
            lid = int(raw_id)
            style_raw = a.get("data-layer-style")
            style: Any
            try:
                style = json.loads(style_raw) if style_raw else None
            except json.JSONDecodeError:
                style = None
            if isinstance(style, dict) and isinstance(style.get("symbol"), dict):
                style["symbol"].pop("imageData", None)  # drop base64 PNGs
            if isinstance(style, dict):
                for key in ("categories", "ranges"):
                    for item in style.get(key) or []:
                        if isinstance(item, dict) and isinstance(item.get("symbol"), dict):
                            item["symbol"].pop("imageData", None)
                if isinstance(style.get("default"), dict):
                    style["default"].pop("imageData", None)
            try:
                opacity = float(a.get("data-layer-starting-opacity") or 1)
            except ValueError:
                opacity = 1.0
            self.layers[lid] = {
                "id": lid,
                "name": a.get("data-layer-name"),
                "title": a.get("data-layer-display-name"),
                "wms_path": a.get("data-layer-url"),
                "type": a.get("data-layer-type"),
                "starting_opacity": opacity,
                "group_ids": self.current_groups(),
                "style": style,
            }
        elif tag == "button" and a.get("data-action") == "description" and (a.get("data-layer-id") or "").isdigit():
            self.descriptions[int(a["data-layer-id"] or 0)] = a.get("data-description") or ""

    def handle_endtag(self, tag: str) -> None:
        if tag == "div" and self.div_stack:
            self.div_stack.pop()
        elif tag == "span" and self.in_header_span:
            self.in_header_span = False

    def handle_data(self, data: str) -> None:
        if self.in_header_span and self.pending_group_name is not None and data.strip():
            self.group_names[self.pending_group_name] = data.strip()
            self.pending_group_name = None
            self.in_header_span = False


def parse_explore(page: str) -> ExploreParser:
    p = ExploreParser()
    p.feed(page)
    p.close()
    return p


def root_group_ids(p: ExploreParser) -> list[int]:
    return sorted(g for g, parent in p.group_parent.items() if parent is None and g in p.group_names)


def parse_ogc_layers(payload: Any) -> dict[str, dict[str, Any]]:
    layers = payload.get("layers") if isinstance(payload, dict) else None
    out: dict[str, dict[str, Any]] = {}
    for item in layers or []:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            out[item["name"]] = item
    return out


def parse_download_ids(page: str) -> set[int]:
    ids: set[int] = set()
    for raw in _DATA_LAYER_RE.findall(page):
        txt = html.unescape(raw[0] or raw[1])
        try:
            ids.add(int(json.loads(txt)["id"]))
        except (ValueError, KeyError, TypeError):
            continue
    return ids


def parse_version_token(page: str) -> str | None:
    m = _VERSION_RE.search(page)
    return m.group(1) if m else None


def geometry_class(layer_id: int | None, geom_type: str | None) -> tuple[str, str]:
    """Return (geometry_class, source) where source is ``catalog`` or ``override``."""
    if layer_id is not None and layer_id in GEOMETRY_CLASS_OVERRIDES:
        return GEOMETRY_CLASS_OVERRIDES[layer_id], "override"
    if not geom_type:
        return "unknown", "catalog"
    return _GEOM_MAP.get(geom_type.upper(), "unknown"), "catalog"


def infer_agency(text: str, links: list[str]) -> list[str]:
    hay = (text + " " + " ".join(links)).lower()
    found = []
    for name, keys in AGENCY_KEYWORDS:
        for k in keys:
            if k in ("nmed",):
                if re.search(r"\bnmed\b", hay):
                    found.append(name)
                    break
            elif k in hay:
                found.append(name)
                break
    return found


_TABLE_NAME_RE = re.compile(r"[a-z0-9_]{1,120}")
_COLUMN_NAME_RE = re.compile(r"[A-Za-z0-9_]{1,63}")
_GEOM_TYPE_RE = re.compile(r"[A-Z]{1,30}")


def clean_link(url: str) -> str | None:
    """A source link as shown to the model: sanitized (no Cc/Cf/Cs characters), http(s) only,
    with an ASCII host. Anything else is dropped."""
    s = sanitize_text(url, 500, html=False)
    if not s or " " in s:
        return None
    try:
        parts = urlsplit(s)
        _ = parts.port
    except ValueError:
        return None
    host = parts.hostname or ""
    if parts.scheme not in ("http", "https") or not host or not host.isascii():
        return None
    if not re.fullmatch(r"[a-z0-9.-]+", host):
        return None
    return s


def source_links(desc_html: str) -> list[str]:
    links = set()
    for url in _LINK_RE.findall(html.unescape(desc_html or "")):
        url = url.rstrip(".,;:")
        if len(url) > 500:
            continue
        clean = clean_link(url)
        if clean:
            links.add(clean)
    return sorted(links)


def clean_column_name(v: Any) -> str | None:
    """unique_column / geom_column from /ogc/layers: a plain identifier, else None."""
    return v if isinstance(v, str) and _COLUMN_NAME_RE.fullmatch(v) else None


def clean_geom_type(v: Any) -> str | None:
    if not isinstance(v, str):
        return None
    u = v.strip().upper()
    return u if _GEOM_TYPE_RE.fullmatch(u) else None


def clean_srid(v: Any) -> int | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v if 0 < v < 1_000_000 else None
    if isinstance(v, str) and v.strip().isdigit():
        n = int(v.strip())
        return n if 0 < n < 1_000_000 else None
    return None


@dataclass
class BuildResult:
    catalog: dict[str, Any]
    warnings: list[str] = field(default_factory=list)


def assemble_catalog(
    explore: ExploreParser,
    ogc: dict[str, dict[str, Any]],
    downloadable: set[int],
    version_token: str | None,
    *,
    fetched_at: str | None = None,
    source: str = PRODUCTION_ORIGIN,
) -> BuildResult:
    warnings = list(explore.warnings)
    roots = root_group_ids(explore)
    layers: list[dict[str, Any]] = []
    group_layer_ids: dict[int, list[int]] = {g: [] for g in explore.group_names}
    for lid, raw in sorted(explore.layers.items()):
        name = raw.get("name") or ""
        if not re.fullmatch(r"[a-z0-9_]{1,120}", name):
            warnings.append(f"layer {lid}: table name not in the expected form; skipped")
            continue
        ogc_item = ogc.get(name) or {}
        geom = ogc_item.get("geometry") or {}
        if not isinstance(geom, dict):
            geom = {}
        desc_html = explore.descriptions.get(lid, "")
        path = [explore.group_names.get(g, str(g)) for g in raw["group_ids"]]
        geom_type = clean_geom_type(geom.get("geom_type"))
        gclass, gsource = geometry_class(lid, geom_type)
        if gclass == "unknown":
            warnings.append(f"layer {lid}: geometry type {geom_type!r} has no geometry_class")
        desc_text = sanitize_text(desc_html, DESCRIPTION_STORE_CAP) or ""
        links = source_links(desc_html)
        for g in raw["group_ids"]:
            group_layer_ids.setdefault(g, []).append(lid)
        layers.append({
            "id": lid,
            "name": name,
            "title": sanitize_text(raw.get("title"), CAP_NAME) or name,
            "wms_path": raw.get("wms_path"),
            "type": raw.get("type"),
            "starting_opacity": raw.get("starting_opacity"),
            "style": raw.get("style"),
            "group_ids": raw["group_ids"],
            "group_path": [sanitize_text(p, CAP_NAME) or "" for p in path],
            "category": sanitize_text(path[0], CAP_NAME) if path else None,
            "geometry_type": geom_type,
            "srid": clean_srid(geom.get("srid")),
            "unique_column": clean_column_name(geom.get("unique_column")),
            "geom_column": clean_column_name(geom.get("geom_column")),
            "in_ogc_catalog": name in ogc,
            "downloadable": lid in downloadable,
            "description_text": desc_text,
            "source_links": links,
            # derived
            "geometry_class": gclass,
            "geometry_class_source": gsource,
            "volatile": lid in VOLATILE,
            "cadence_note": VOLATILE.get(lid),
            "inferred_agency": infer_agency(desc_text, links),
            "personal_data_note": PERSONAL_DATA_NOTE if name in PERSONAL_DATA_TABLES else None,
            "hidden": False,
        })

    ui_names = {la["name"] for la in layers}
    hidden_names = []
    for n in sorted(n for n in ogc if n not in ui_names):
        if _TABLE_NAME_RE.fullmatch(n):
            hidden_names.append(n)
        else:
            warnings.append("an OGC table name is not in the expected form; skipped")
    hidden_tables = []
    for n in hidden_names:
        geom = (ogc.get(n) or {}).get("geometry") or {}
        if not isinstance(geom, dict):
            geom = {}
        geom_type = clean_geom_type(geom.get("geom_type")) if geom else None
        gclass, _ = geometry_class(None, geom_type)
        hidden_tables.append({
            "name": n,
            "geometry_type": geom_type,
            "srid": clean_srid(geom.get("srid")) if geom else None,
            "unique_column": clean_column_name(geom.get("unique_column")) if geom else None,
            "geom_column": clean_column_name(geom.get("geom_column")) if geom else None,
            "geometry_class": gclass,
            "has_geometry": bool(geom),
            "never_exposed": n in NEVER_EXPOSED,
            "personal_data_note": PERSONAL_DATA_NOTE if n in PERSONAL_DATA_TABLES else None,
        })

    groups = [
        {"id": g, "name": sanitize_text(n, CAP_NAME), "parent_id": explore.group_parent.get(g),
         "layer_ids": sorted(set(group_layer_ids.get(g, [])))}
        for g, n in sorted(explore.group_names.items())
    ]
    out = {
        "schema_version": CATALOG_SCHEMA_VERSION,
        "source": source,
        "note": "Metadata only. Data are subject to the EnviroData-NM Terms (" + PRODUCTION_ORIGIN + "/terms).",
        "fetched_at": fetched_at or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "version_token": version_token,
        "counts": {
            "ui_layers": len(layers),
            "groups": len(explore.group_names),
            "root_groups": len(roots),
            "ogc_tables": len(ogc),
            "downloadable": sum(1 for la in layers if la["downloadable"]),
        },
        "root_groups": [{"id": g, "name": sanitize_text(explore.group_names[g], CAP_NAME)} for g in roots],
        "groups": groups,
        "hidden_ogc_tables": hidden_names,
        "hidden_tables": hidden_tables,
        "download_blocked_ids": sorted(la["id"] for la in layers if not la["downloadable"]),
        "layers": layers,
    }
    return BuildResult(out, warnings)


Fetch = Callable[[str, dict[str, Any] | None], Awaitable[Any]]


async def build_catalog_async(
    get_text: Callable[[str, dict[str, Any] | None], Awaitable[str]],
    get_json: Callable[[str, dict[str, Any] | None], Awaitable[Any]],
    *,
    progress: Callable[[int, int, str], Awaitable[None]] | None = None,
) -> BuildResult:
    """Fetch the 9 catalog sources (via the throttled client) and assemble the catalog."""
    total = 9
    step = 0

    async def tick(msg: str) -> None:
        nonlocal step
        step += 1
        if progress is not None:
            await progress(step, total, msg)

    home = await get_text("/", None)
    token = parse_version_token(home)
    await tick("catalog: version token")
    explore = parse_explore(await get_text("/explore/", None))
    await tick("catalog: layer tree")
    ogc = parse_ogc_layers(await get_json("/ogc/layers", None))
    await tick("catalog: OGC tables")
    dl: set[int] = set()
    for gid in root_group_ids(explore):
        dl |= parse_download_ids(await get_text("/data/x", {"group_id": gid}))
        await tick("catalog: downloadability")
    return assemble_catalog(explore, ogc, dl, token)
