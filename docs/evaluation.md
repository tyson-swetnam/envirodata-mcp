# EnviroData-NM: 360-degree evaluation for MCP server design


- **Target:** https://envirodata-nm.unm.edu (EnviroData-NM, the New Mexico Environmental Resource Database)
- **Evaluation date:** 2026-12-02
- **Method:** Six survey dimensions, each checked again independently. All requests were unauthenticated GET, HEAD or OPTIONS, at about one request per second. Nothing was POSTed, nobody logged in, and no forms were submitted.
- **Evidence labels:** **observed** means a request was made and its HTTP status and body were checked. **inferred** means the behaviour was read from the site's JavaScript or help text, and the endpoint was not called. Corrections from the verification pass are applied throughout. Claims found to be wrong were dropped or fixed.

---

## 1. Executive summary

- **What the site is.** EnviroData-NM is a free, public map and data portal created under the 2021 Environmental Database Act (HB51). Natural Heritage New Mexico (NHNM) maintains it at the UNM Museum of Southwestern Biology. The footer also credits the Earth Data Analysis Center (EDAC). The app is Flask on gunicorn behind Apache 2.4.58 (Ubuntu). Maps and features come from MapServer, run through Python MapScript, reading PostGIS tables in the `gis` schema.
- **What it holds.**
  - **140 public map layers**, organized into 6 topic categories and 61 groups.
  - A machine-readable OGC catalog of **152 PostGIS tables**. That is the 140 UI layers plus 12 hidden, legacy or test tables.
  - The homepage credits 5 state agencies: NMED, EMNRD, NMDGF, SLO and NMDOH. Going by the layer descriptions, those agencies supply only about half the layers. The rest are federal (EPA, USGS, USFWS, NIFC, MTBS, Census, HIFLD, BLM), academic (NHNM/NMRipMap, NMBGMR, NMFWRI) or NGO data.
- **Public API, usable without login.** The site documents no API, but these endpoints work anonymously:
  - `GET /ogc/layers`: JSON catalog of all tables.
  - `GET /ogc/attributes/<layer>`: paged JSON attribute queries with a bbox, an AOI polygon, structured filters, sorting and distinct values. This is the most useful endpoint.
  - Per-layer WMS 1.3.0 and WFS 2.0 from MapServer. WFS returns GML only.
  - MVT vector tiles. They carry feature ids only, no attributes.
  - `GET /data/download/layer/<id>?format=geojson|gpkg|kml|shp`: whole-layer export. 123 layers can be downloaded; the other 17 return 403.
  - `GET /explore/api/placename-search?q=`: a GNIS gazetteer.
  - `GET /explore/api/public-layer/1/geojson?bbox=`: GNIS place points as GeoJSON.
- **Account-only features.** Projects (an AOI, background PDF/SHP/KMZ outputs, revisions, sharing), report templates, asynchronous PDF reports and saved maps. Everything known about them comes from the JS and the help page.
  - Login is a JSON `POST /auth/login {username,password}`. It creates a Flask signed-cookie session. There is **no CSRF token**.
  - Protected routes answer with `302 → /auth/login?next=...` rather than 401.
- **Traps for an MCP client:**
  1. WFS and WMS 1.3.0 use **lat,lon** axis order. `/ogc/attributes` and the GeoJSON endpoints use **lon,lat**.
  2. Self-referencing URLs and trailing-slash redirects use **http://**. Force https, and never let a POST follow a redirect.
  3. The default WMS styles are invisible for some polygon and line layers, such as counties and roads. The UI styles the MVT tiles in the browser instead.
  4. WFS will not return JSON. A JSON request gets HTTP 200 with a leaked `Status: 400` in the body.
  5. `GetFeatureInfo` returns HTTP 500.
  6. Some requests stall for about 5 seconds. Use a 30-second timeout and retries.
  7. Errors come in two shapes: Werkzeug HTML pages and JSON `{"error": ...}`.
- **Governance limit.** The Terms say: *"Under no circumstances are data to be distributed in any fashion to outside parties."* That conflicts with the homepage's "Free — Public access, no license required". The safest design is a per-user, live-proxy MCP server that does not cache or re-serve datasets and that attaches the site's disclaimers to its output. Ask NHNM (nhnm@unm.edu) before any shared or public deployment.
- **Privacy issue.** `/auth/signup` sends 142 existing usernames to every anonymous visitor in an inline JS array. This should be reported to the operators. The MCP server must never read or display that list.
- **Next step.** Log in with your credentials and run the read-only checklist in section 9 to fill in the account-only API details.

---

## 2. Site map and feature inventory

### 2.1 Pages (anonymous GET)

| Path | Status | Notes |
|---|---|---|
| `/` | 200 | Homepage, 57 KB. Stats tiles: "140 Individual data layers / 5 Contributing state agencies / Free". Contains the login modal. Sets no cookie. |
| `/explore/` | 200 | OpenLayers map app. 1.28 MB of HTML (165 KB gzipped). The whole layer tree is rendered server-side as `data-*` attributes, with about 280 KB of inline JS. |
| `/explore`, `/data`, `/projects`, `/admin` | 308 | Werkzeug strict-slash redirect to an **http://** URL with a trailing slash. Apache then 301s that back to https. |
| `/data/` | 200 | Data catalog of topic cards, 200 KB. Inline JS constants `DB_CARDS` (6 entries) and `SEARCH_INDEX` (201 entries). |
| `/data/<anyslug>?group_id=N` | 200 / 400 / 404 | Group page with a layer table and download menus. The slug is ignored. |
| `/help` | 200 | Full 8-section user guide, 76 KB. This is the main documentation. |
| `/cms/about/` | 200 | Legislative directive (HB51) and NHNM background. `/cms/about` 308-redirects to an http URL. |
| `/cms/help/` | 200 | Stub with links to `/ticket`, `/tutorials` and `/faq`. |
| `/terms` | 200 | Terms & Conditions and disclaimers. |
| `/ticket` | 200 | Support form with one textarea. Submits by POST to `/admin/create_issue`. |
| `/tutorials`, `/faq` | 200 | Placeholder text only: "Hey dev please put something here". |
| `/admin/agency-links-home` | 200 | Public despite the `/admin` path. "Collaborating Agencies" page with 6 agency blurbs. |
| `/agency-links` | 404 | Linked from the nav but broken. The JS click handler goes to `/admin/agency-links-home` instead. |
| `/auth/signup` | 200 | Registration form. Exposes the `existingUsernames` array (142 entries). |
| `/auth/login`, `/auth/logout`, `/auth/reset_email`, `/auth/register` | 405 on GET | `Allow: OPTIONS, POST`. JSON POST only. |
| `/auth/profile` | 302 | Redirects to `/auth/login?next=%2Fauth%2Fprofile`. |
| `/projects/` | **200** | Body says "You must be logged in to view your projects." The page title is "Explore", a template quirk. |
| `/admin/` | 302 | Redirects to login and sets a flash `session` cookie. |
| `/robots.txt`, `/sitemap.xml`, `/.well-known/security.txt`, `/favicon.ico`, `/privacy`, `/cms/privacy/`, `/cms/`, `/cms/terms/`, `/api`, `/api/`, `/geojson`, `/detail` | 404 | No crawl directives, no privacy page, no API docs. The favicon is at `/static/favicon.ico`. |

### 2.2 Features by audience

| Feature | Anonymous | Logged in | Backing |
|---|---|---|---|
| Browse the layer tree, toggle layers, set opacity, view legend and description | yes | yes | `/explore/` HTML, `/ogc/mvt` |
| Identify a feature on click | yes | yes | `POST /ogc/identify` (inferred) |
| Place-name and coordinate search (DD, DDM, DMS) | yes | yes | `GET /explore/api/placename-search` |
| Measure distance and area | yes | yes | client-side |
| Attribute Search: table, filters, area filter, CSV/SHP export | yes | yes | `/ogc/attributes`, `POST /ogc/geometry`, shp-write in the browser |
| Download a whole layer (GeoJSON, GPKG, KML, SHP) | yes, 123 layers | yes | `/data/download/layer/<id>` |
| Add an external layer (WMS, Esri MapServer or FeatureServer) | yes | yes | `GET /explore/api/external-service-check` (server-side proxy) |
| Upload a file as a session-only layer | UI is visible; auth unknown | yes | `POST /explore/api/upload-file-layer` |
| Make a Map (GeoPDF) | UI is visible; auth unknown | yes | `POST /explore/api/make-map` |
| Generate a report (template or quick) | **no**, shows a login prompt | yes | `/explore/api/reports*`, `/explore/api/quick-report/*` |
| Save a map and share its link | no | yes | `/projects/api/saved-maps` |
| Open a shared map link `?map=<uuid>` | probably (an unknown uuid gives a JSON 404, not a 302) | yes | `/projects/api/saved-maps/by-uuid/<uuid>` |
| Projects: create, revise the AOI, get outputs, add documents, share, transfer | no | yes | `/projects/*` |
| Report template editor | no | yes | `/projects/reports/<id>/edit` |
| Secure (restricted) layers | no | **admin only**, per a JS comment | `/explore/api/secure-layer/<id>/geojson` |
| Edit data-catalog card icons | no | admin | `/data/update-icon/<id>`, `/data/upload_image` |
| Submit a support ticket | yes | yes | `POST /admin/create_issue` |

---

## 3. Featured data

### 3.1 Two catalogs, one shared key

**UI catalog: 140 layers.** These are the `input.data-layer-checkbox` elements in `/explore/`. The same 140 appear in the `/data/` `SEARCH_INDEX`.

- Each checkbox carries:
  - `data-layer-id`: a number from 17 to 332.
  - `data-layer-name`: the PostGIS table name, which is also the OGC layer name.
  - `data-layer-display-name`.
  - `data-layer-url`: always `/ogc/wms/<name>`.
  - `data-layer-type`: always `ogc_wms`.
  - `data-layer-starting-opacity`.
  - `data-layer-style`: symbology JSON, present on 128 of the 140.
- Group membership comes only from nesting inside `div.layer-group[data-group-id]`.
- Layer descriptions are in `data-description` on a separate `button.menu-item[data-action=description]`. Group descriptions are inline `showGroupDescription(name, html)` calls.
- The page has no default-visible or secure flags. Every layer starts unchecked.

**OGC catalog: 152 tables.** `GET /ogc/layers` returns one entry per table:

```
{name, geometry:{geom_column, srid, geom_type, unique_column},
 services:{wms:{url, has_custom_style}, wfs:{url, has_custom_style}}}
```

It includes all 140 UI layers plus 12 the UI does not show: `active_mines`, `ejscreen_lessthanhighschool`, `epa_air_now_monitor_sites`, `harvested_layers` (no geometry), `hd_low_life_expectancy_low_life_expectancy`, `nm_ownership_2021`, `nmasthmaedvisits_age10to17_smallareas_asthma_emergency_departme`, `onrws_merged`, `ose_conveyances_conveyances`, `pad_us_4_0_padus_4_0_iucn_category_and_other_conservation_areas`, and the test tables `pointtest` and `polytest`.

**Keys.**
- `/data/download/layer/<id>` takes the numeric layer id. `/ogc/*` takes the table name. The MCP server has to keep its own id↔name map, built by parsing `/explore/` or the `/data/` group pages.
- Group ids and layer ids are separate number series that overlap. For example, group 82 is "Air Quality" but layer 82 is "Active State Trust Land Leases".
- `/data/<slug>?id=` uses a third series, the card id. Card 7 maps to group 11, and `id=71` resolves to group 78.

**Geometry types.**

| Scope | MULTIPOLYGON | POINT | MULTILINESTRING | GEOMETRY | POLYGON | none |
|---|---|---|---|---|---|---|
| 140 UI layers | 86 | 34 | 14 | 6 (the WBD HUC layers) | 0 | 0 |
| All 152 OGC tables | 91 | 37 | 15 | 7 | 1 | 1 (`harvested_layers`) |

- SRID is 4326 for all 151 tables that have geometry.
- `unique_column` is `edb_id` for 148 tables and `id` for 3 (`active_mines`, `pointtest`, `polytest`).
- `geom_column` is `geometry` for 149 tables and `geom` for 2.
- `has_custom_style` is false for every table.

**UI styles.**
- Types: simple 62, categorized 55, graduated 11, none 12. The 12 unstyled layers are the 11 ONRW layers and HUC8.
- Style JSON keys: `geometry_type`, `type`, `opacity` (0–100), `attribute`, `attribute_alias`, `categories[{value,label,fill,stroke,symbol}]`, `ranges[{min,max,label,...}]`, `default`, `symbol{type:'picture', imageData(base64 PNG), size, rotation}`, `fill`, `stroke`.
- `nm_geology` has the most classes, 166 categories.
- Starting opacity is 1.0 for 110 layers, 0.65 for 15, 0.75 for 12, and 0.8, 0.7 and 0.5 for one layer each.

### 3.2 Layers by category

| Category (root group_id) | Sub-groups / layers | Highlights |
|---|---|---|
| Environmental Quality (11) | 13 / 27 | Air permits (7 classes), EPA AirNow current conditions, nonattainment areas. Contaminated sites: brownfields, Superfund, hazardous waste, VRP, SCP active and closed. Mining. Water quality: aquifer sensitivity, 303(d) impaired waters 2026, OSE drinking-water sources, groundwater discharge permits, dairies, NPDES. |
| Ecosystem Conservation and Restoration (10) | 13 / 30 | CHAT (8 layers), Important Bird and Plant Areas, ONRWs (11: streams, lakes, wetlands), SWAP COAs 2025, NMED restoration projects (4), NMFWRI vegetation treatments, PAD-US GAP status, RCOAs, USFWS critical habitat. |
| Wetlands, Forests, and Ecosystems (25) | 14 / 32 | NWI (3), fire (NIFC current incidents and perimeters, MTBS), State Forestry priority landscapes, NMRipMap (5 regions × levels 1–3 = 15), NHD streams, waterbodies and catchments, WBD HUC2 through HUC12. |
| Community Health (29) | 5 / 12 | Child asthma ED visits (NMDOH), poverty by census tract, EJScreen health (3) and socioeconomic (6) indicators, 2020 population (NMCDC). |
| Energy Development (30) | 5 / 17 | OCD oil and gas wells (142,489 in `wellspublicmap_wells_large_scale`), facilities, C-141 releases, production areas. USGS orphan wells, HIFLD transmission lines 2026, SLO renewables, USGS wind turbines and utility-scale solar, SLO leases (6) and rights-of-way. |
| Reference (35) | 5 / 22 | NLCD 2024, SWAP and Omernik L4 ecoregions, geology, geomorphology, soils. PLSS (3). Roads and railroads. Colonias and places. Boundaries: SLO trust-land leases, state parks, counties, tribal lands, HUC8, BLM surface management. |

**Selected layers** (id, table name, feature count where measured):

| id | Table | Features |
|---|---|---|
| 37 | `air_facilities_major_title_v` | 136 |
| 36 | `air_facilities_minor` | 440 |
| 20 | `air_facilities_nonactive` | 2,187 |
| 71 | `nm_counties_counties` | |
| 272 | `wellspublicmap_wells_large_scale` | 142,489 |
| 332 | `airnow_nm_current` | |
| 275 / 276 | NIFC current incidents / perimeters | |
| 239 / 240 / 241 | Impaired streams / lakes / subwatersheds 2026 | |
| 324 | `nm_geology` | |
| 238 | `nlcd_nm_2024_nlcd_nm_2024_v2` | |

The full id/name/title list by group can be regenerated by parsing `x_explore.html`.

### 3.3 Layers by source

These counts are inferred from description text and links, so they are approximate.

| Source | Layers |
|---|---|
| NMED | 38 |
| EMNRD (OCD 5, Forestry 2, State Parks 1, PLSS 3) | 11 |
| NMDGF | 10 |
| State Land Office | 9 |
| NMDOH | 2 |
| **Subtotal: the 5 credited agencies** | **70** |
| Federal: EPA (EJScreen, WATERS/NHD, AirNow, NPDES), USGS (WBD, MRDS, PAD-US, wind, solar, NLCD), USFWS, NIFC, MTBS, HIFLD, Census, BLM, Omernik | 38 |
| Academic: NHNM/UNM 16, NMBGMR 2, NMFWRI 1 | 19 |
| NM OSE | 2 |
| Other: NMCDC, CBI | 2 |
| Audubon | 1 |
| Unknown: "Auto-created from harvest service" (roads, railroads, colonias, places) and counties | 8 |

- **Agency count is inconsistent across the site:**
  - The homepage says 5 agencies.
  - `/admin/agency-links-home` lists 6. It calls NMDGF the "Department of Wildlife" and lists NM State Forestry separately.
  - The nav lists 7, adding the Historic Preservation Division and the Public Regulation Commission. Neither has any layers.
- **No structured metadata.** There is no field for agency, date, license, update frequency or schema. Provenance exists only as prose and links in the descriptions. 129 descriptions are HTML and 11 are plain text, some of them auto-generated placeholders.
- **Update cadence** is stated for only a few layers:
  - AirNow (332): hourly, "preliminary".
  - NIFC incidents (275): near real-time, last 7 days.
  - NIFC perimeters (276): "updated frequently during active fire events".
  - Other layers carry a vintage year in their name, such as the 2026 impaired waters.
  - There is no site-wide changelog.

### 3.4 The /data/ catalog

- **`DB_CARDS`** has 6 entries shaped `{id, group_id, name, icon, child_count, layer_count=0, description=''}`. Card-to-group mapping: 7→11, 6→10, 25→25, 26→29, 27→30, 31→35.
- **`SEARCH_INDEX`** has 201 entries (61 groups and 140 layers) shaped `{id, name, type: group|layer, description (HTML), root_group_id, root_group_name}`. Search runs only in the browser.
- **Crawling.** `GET /data/x?group_id=<root>` returns every nested sub-group and layer under that root, so 6 requests cover the whole catalog. Each layer row's download button carries a `data-layer` JSON, for example `{"id":37,"name":"Major-Title V","status":"active","type":"ogc_wms","url":"/ogc/wms/air_facilities_major_title_v"}`.
- **Downloads.** 123 layers can be downloaded. **17 are blocked**: 63, 69, 75, 76, 77, 78, 79, 80, 81, 82, 149, 216, 271, 272, 277, 298, 332.
  - The blocked set covers the OCD oil and gas layers, SLO leases, rights-of-way and renewables, State Trust Land leases, NMFWRI vegetation treatments, child asthma, and AirNow.
  - A blocked layer has no download button on its group page, and the server returns `403 "Downloads are disabled for this layer"`.
  - The `/explore/` UI still shows a download button for all 140 layers.
  - All 8 CHAT layers can be downloaded.

### 3.5 Formats

| Channel | Formats |
|---|---|
| `/data/download/layer/<id>` | GeoJSON (CRS84, all attributes plus `edb_id`), GPKG, KML, SHP (as a .zip). `csv` returns 400 "Unsupported format". |
| WMS GetMap | PNG, JPEG, PNG 8-bit, JPEG-PNG, SVG, TIFF, PDF, KML/KMZ (placemarks without attributes), MVT/protobuf, `application/json` (UTFGrid). Only PNG, JSON, KML and SVG were tested. |
| WFS GetFeature | GML 2.1.2, 3.1.1 and 3.2.1 **only** |
| MVT | `.pbf`, one layer per tile, `id` property only |
| `/ogc/attributes` | JSON with native types and display-alias keys, no geometry |
| Reports and projects (account) | PDF reports, GeoPDF maps, project outputs as PDF, SHP and KMZ, exports as CSV and SHP |
| Uploads (account) | .geojson, .json, .zip (SHP), .kml, .kmz, .gpkg, with a 25 MB limit enforced in the browser |

---

## 4. Geospatial and OGC services: request templates

Base URL: `https://envirodata-nm.unm.edu`. `{layer}` is a table name from `/ogc/layers`.

**Axis order:**
- WMS 1.3.0 with EPSG:4326, and WFS 2.0 or 1.1, take `BBOX=minLat,minLon,maxLat,maxLon` and return `gml:pos` as "lat lon".
- `/ogc/attributes`, `/explore/api/public-layer` and the GeoJSON downloads use `minLon,minLat,maxLon,maxLat`.

### 4.1 Discovery

```
GET /ogc/                         -> 200 JSON {message, services{WMS,WFS}, endpoints{layers}, mapscript_available:true}
GET /ogc/layers                   -> 200 JSON, 58 KB, 152 layers (service URLs are http://; rewrite them to https)
GET /explore/                     -> 200 HTML; parse checkboxes, groups, styles, descriptions
GET /data/                        -> 200 HTML; DB_CARDS + SEARCH_INDEX
GET /data/x?group_id={root_id}    -> 200 HTML; nested tree including downloadability
```

`/ogc/wms` returns 404: there is no global WMS. Each layer has its own endpoint, backed by one mapfile per layer.

### 4.2 WMS (per layer)

```
# Capabilities: WMS 1.3.0, MaxWidth/MaxHeight 4096, CRS EPSG:4326 and EPSG:3857,
# a per-layer EX_GeographicBoundingBox, queryable="0"
GET /ogc/wms/{layer}?SERVICE=WMS&VERSION=1.3.0&REQUEST=GetCapabilities

# Map image, version 1.3.0, EPSG:4326 (BBOX in lat/lon order)
GET /ogc/wms/{layer}?SERVICE=WMS&VERSION=1.3.0&REQUEST=GetMap&LAYERS={layer}&STYLES=
    &CRS=EPSG:4326&BBOX={minLat},{minLon},{maxLat},{maxLon}&WIDTH=512&HEIGHT=512
    &FORMAT=image/png&TRANSPARENT=true
# Map image, version 1.1.1, EPSG:3857
GET /ogc/wms/{layer}?SERVICE=WMS&VERSION=1.1.1&REQUEST=GetMap&LAYERS={layer}&STYLES=
    &SRS=EPSG:3857&BBOX={minX},{minY},{maxX},{maxY}&WIDTH=512&HEIGHT=512&FORMAT=image/png&TRANSPARENT=true
# Other FORMAT values: application/json (UTFGrid),
# application/vnd.google-earth.kml+xml (vector placemarks, no attributes), image/svg+xml

# Legend image. SLD_VERSION is required; without it the server returns HTTP 500
GET /ogc/wms/{layer}?SERVICE=WMS&VERSION=1.3.0&REQUEST=GetLegendGraphic&LAYER={layer}&FORMAT=image/png&SLD_VERSION=1.1.0&STYLE=default

# Server-side SLD style
GET /ogc/wms/{layer}?SERVICE=WMS&VERSION=1.3.0&REQUEST=GetStyles&LAYERS={layer}&SLD_VERSION=1.1.0

# Link from the WMS layer to its WFS
GET /ogc/wms/{layer}?SERVICE=WMS&VERSION=1.1.1&REQUEST=DescribeLayer&LAYERS={layer}&SLD_VERSION=1.1.0

# ISO 19139 metadata (about 9.9 KB, mostly empty)
GET /ogc/wms/{layer}?request=GetMetadata&layer={layer}
```

**Caveats:**
- **Blank images.** `nm_counties_counties` and `roads_interstate_highways` come back as fully transparent PNGs of about 334–348 bytes. Their default SLD sets fill and stroke opacity to 0. Point layers and `nm_geology` do render.
- A `WIDTH` or `HEIGHT` over 4096 returns a Flask HTML 500 page.
- **`GetFeatureInfo` returns HTTP 500** in every version and format tried, because no layer is queryable. Do not use it.
- WCS is disabled.
- A bare `/ogc/wms/{layer}` with no parameters returns 200 with `Content-Type: None` and an empty body.

### 4.3 WFS (per layer)

The canonical path is `/ogc/wfs/{layer}`. The same service also answers at `/ogc/wms/{layer}?SERVICE=WFS`.

```
GET /ogc/wfs/{layer}?SERVICE=WFS&VERSION=2.0.0&REQUEST=GetCapabilities
GET /ogc/wfs/{layer}?SERVICE=WFS&VERSION=2.0.0&REQUEST=DescribeFeatureType&TYPENAMES={layer}
    # XSD: every column is typed string, plus msGeometry
GET /ogc/wfs/{layer}?SERVICE=WFS&VERSION=2.0.0&REQUEST=GetFeature&TYPENAMES={layer}&RESULTTYPE=hits
    # numberMatched: 136 for Title V, 142489 for the wells layer
GET /ogc/wfs/{layer}?SERVICE=WFS&VERSION=2.0.0&REQUEST=GetFeature&TYPENAMES={layer}
    &COUNT={n}&STARTINDEX={k}
    &BBOX={minLat},{minLon},{maxLat},{maxLon},urn:ogc:def:crs:EPSG::4326
    &PROPERTYNAME={a},{b}&SORTBY={col}%20DESC&SRSNAME=EPSG:3857
# WFS 1.1.0 with an OGC Filter (checked with county=Lea)
GET /ogc/wfs/{layer}?SERVICE=WFS&VERSION=1.1.0&REQUEST=GetFeature&TYPENAME={layer}&MAXFEATURES=3
    &FILTER=<url-encoded <Filter><PropertyIsEqualTo><PropertyName>county</PropertyName><Literal>Lea</Literal></PropertyIsEqualTo></Filter>>
```

- Versions 2.0.0, 1.1.0 and 1.0.0 are supported.
- Supported features: paging, sorting, standard filters, `RESULTTYPE=hits`, ResourceId, and reprojection to EPSG:3857. Transactions and locking are not supported.
- **GML only.** `OUTPUTFORMAT=application/json` or `geojson` gets HTTP 200 with `Content-Type: None`. The body starts `Status: 400 Bad request` and contains an `ows:ExceptionReport`. The client has to detect this from the body.
- When `COUNT` is set, `numberMatched` reads "unknown" and a `next` link appears only sometimes. Use `RESULTTYPE=hits` to get totals.
- The server sets no feature cap. **Always send COUNT.** Without it, a wells request would stream all 142k features.

### 4.4 Vector tiles

```
GET /ogc/mvt/{layer}/{z}/{x}/{y}.pbf
```

- Returns 200 `application/vnd.mapbox-vector-tile` with `Cache-Control: public, max-age=3600` and `Access-Control-Allow-Origin: *`.
- Each tile holds one layer named after the table, with extent 4096. Features carry **only an `id` property**.
- An empty tile returns 204.
- Errors: z above 22 gives 400 "Invalid zoom level"; a bad x or y gives 400 "Invalid tile coordinates"; an unknown layer gives a JSON 404.
- The UI only requests up to zoom 16.

### 4.5 Attribute API (the main JSON data API)

```
GET /ogc/attributes/{layer}?limit=100&offset=0
    [&order_by={col}&order_dir=asc|desc]
    [&bbox={minLon},{minLat},{maxLon},{maxLat}]               # EPSG:4326, intersects
    [&aoi_coordinates=<urlenc JSON ring [[lon,lat],...]>]     # exact polygon filter
    [&filters=<urlenc JSON>]
    [&ids_only=1]
GET /ogc/attributes/{layer}/values?field={raw_column}[&bbox=...][&aoi_coordinates=...]
```

**Filters.** The JSON format comes from the JS `serializeFilters` function. It was checked with county equals Lea on the Title V layer, which gave a total_count of 26:

```json
{"group_logic":"OR","groups":[{"logic":"AND","filters":[{"field":"county","operator":"equals","value":"Lea"}]}]}
```

- Operators: `equals, notEquals, contains, notContains, greaterThan, greaterOrEqual, lessThan, lessOrEqual, blank, notBlank`.
- **A malformed filter is ignored silently.** total_count stays the same and no error is returned, so the MCP server must validate filters before sending them.

**Response:**

```
{columns, display_columns, column_aliases,
 features:[{properties:{<Display Alias>: value, ..., id, mvt_id}}],
 total_count, returned_count, limit, offset, order_by, order_dir}
```

- **Keys.** Properties are keyed by display alias, such as "Facility Name". `values?field=` takes the raw column name, such as `county`. Rows carry `id` and `mvt_id`, which match the MVT `id`; `edb_id` is not exposed under that name.
- **Quirks.** For the wells layer, `columns` lists `id` twice. Point layers often include Latitude and Longitude columns.
- **Types.** Values keep their native JSON types, unlike WFS DescribeFeatureType, which reports everything as string.
- **ids_only.** `ids_only=1` returns `{ids, row_keys, returned_count, truncated}`.
- **Limits.** `limit=0` is treated as 1. **The server has no upper limit**: limit=100000 was accepted. The UI limits itself to 100 rows per page, 5,000 for selection and 50,000 for export.
- **Distinct values.** `values` returns at most 1,000 entries and sets `truncated:true` when it cuts off.
- **Errors.** An unknown layer gives 404 `{"error":"Layer 'x' not found"}`. A bad or missing field gives 400 `{"error":"Unknown field '...'"}`.
- **Untested parameters.** Only limit, offset, bbox, aoi_coordinates, filters and ids_only were exercised. It is not yet known whether `order_by` takes raw or alias column names.

**"What's here" without POST:** call `/ogc/attributes/{layer}?bbox=<tiny box around the point>` for each layer of interest. This was checked with counties at Albuquerque.

### 4.6 Other public endpoints

```
GET /data/download/layer/{layer_id}?format=geojson|gpkg|kml|shp
    # Whole statewide layer; no bbox or limit parameters. Generated on every request
    # (Last-Modified = now, temporary file name) despite Cache-Control max-age=1y.
    # Supports Range requests (206). Blocked layers return 403.
    # A HEAD request runs the full export too, so do not HEAD many layers.
GET /explore/api/placename-search?q={text}
    # {groups:[{name:<class>, items:[{id,search,name,class,county,lon,lat,bbox}]}]}
GET /explore/api/public-layer/1/geojson?bbox={minLon},{minLat},{maxLon},{maxLat}
    # GNIS place points as a FeatureCollection. No result cap (a 0.8x0.6 degree box returned 2,967 features, 2 MB).
    # Ids 2 and 3 return 404.
GET /projects/api/saved-maps/by-uuid/{uuid}
    # An unknown uuid returns a 404 JSON {"error":"Saved map not found"}, not a login redirect,
    # so share links are probably public.
GET /explore/api/external-service-check?type=wms|esri-map|esri-feature&url={url}
    # Server-side proxy. Without parameters it returns a 400 JSON. Not exercised with a URL.
```

### 4.7 POST-only map endpoints (inferred, not called)

```
POST /ogc/identify          JSON {lon, lat, buffer_meters, layers:[names]} -> {results:{<layer>:[props]}}
                            The UI uses buffer = max(156543.03/2^zoom*5, 5) metres.
                            OPTIONS shows Allow: OPTIONS, POST. GET returns 405.
POST /ogc/geometry/{layer}  JSON {ids:[...], aoi?:GeoJSON} -> {features:[{id, geometry}]}
                            Used by the UI for SHP export and add-to-project.
```

The JS calls both for anonymous users, so they probably need no login. They are read-only in effect but use the POST method.

---

## 5. Project and report services (authenticated)

Everything in this section is **inferred** from `x_explore.html`, `x_data.html`, `/auth/signup` and `/help`, except the status codes in the "Observed anonymously" column.

### 5.1 Endpoints and payloads

| Purpose | Method and path | Request | Response | Observed anonymously |
|---|---|---|---|---|
| List my projects | GET `/explore/api/user-projects` | none | `[{id,title}]` | 302 to login |
| Project detail and AOI | GET `/projects/<id>/detail` | none | `{geometry (GeoJSON 4326), title, ...}` | 302 to login |
| Create a project | POST `/projects/create` | JSON `{title, description, geometries:[GeoJSON geom]}` | `{success, project_id, error}` | GET returns 405 |
| Parse an AOI file | POST `/projects/upload-aoi` | multipart `file`, 25 MB limit in the browser | `{success, mode:'geometries'\|'layers', geometries, layers:[{name}], temp_token, error}` | GET returns 405 |
| Choose AOI layers from an upload | POST `/projects/upload-aoi/layer` | JSON `{temp_token, layer_names:[...]}` | `{success, geometries}`; polygons only | GET returns 405 |
| Attach a file to a project | POST `/explore/api/add-file-to-project` | multipart `{project_id, file, filename, file_type: report_pdf\|map_pdf\|csv\|shapefile}` | non-2xx with `{error}` on failure | GET returns 405 |
| List report templates | GET `/explore/api/reports` | none | `{reports:[{id,name,section_count,description,is_own}]}` | 302 to login |
| Generate a template report | POST `/explore/api/reports/<id>/generate` | JSON `{bbox:"minLon,minLat,maxLon,maxLat", aoi_geojson: Polygon\|MultiPolygon}` | `{job_id}` or `{error}` | GET returns 405 |
| Generate a quick report | POST `/explore/api/quick-report/generate` | JSON `{bbox, aoi_geojson, layer_ids:[int>0], secure_layer_ids:[int]}` | `{job_id, skipped?, error?}` | GET returns 405 |
| Check job status | GET `/explore/api/reports/jobs/<job_id>/status` | none | `{status:'done'\|'error'\|..., percent, current_step, completed_steps, total_steps, error}` | not called |
| Get job result | GET `/explore/api/reports/jobs/<job_id>/result` | none | PDF blob; filename in Content-Disposition, default `report.pdf` | not called |
| Save a quick report as a template | POST `/explore/api/quick-report/save` | JSON `{name, layer_ids, secure_layer_ids}` | `{report_id, edit_url}`; the UI then opens `/projects/reports/<id>/edit` | GET returns 405 |
| Template editor | GET `/projects/reports/<id>/edit` | none | HTML | not called |
| Save a map | POST `/projects/api/saved-maps` | JSON `{name, state:{version:1, center_4326:[lon,lat], zoom, basemap, layers:[{id,visible,opacity}]}}` | `{uuid, share_url}`; share links look like `/explore/?map=<uuid>` | the list (GET) returns 302 |
| Load a saved map | GET `/projects/api/saved-maps/by-uuid/<uuid>` | none | `{state}` | unknown uuid returns a 404 JSON |
| Make a GeoPDF | POST `/explore/api/make-map` | JSON `{map_image (PNG data URL), map_width, map_height, extent_3857, extent_4326, title, subtitle, paper_size: letter\|tabloid, orientation: landscape\|portrait, notes, visible_layers:[{display_name,name,url,type}], basemap}` | PDF blob | GET returns 405; auth unknown |
| Upload a session-only layer | POST `/explore/api/upload-file-layer`, then `/layer` with JSON `{temp_token, layer_name}` | multipart `file` | `{success, mode, feature_collection, feature_count, geometry_types, warnings, temp_token, layers[]}` | GET returns 405; auth unknown |
| Secure layer data | GET `/explore/api/secure-layer/<id>/geojson?bbox=` | none | GeoJSON | 302 to login; admin-only per a JS comment |

### 5.2 Flows

- **Report.**
  1. Define the AOI. It can be a rectangle, a polygon, a point or line buffered in feet (default 1000 ft, via `turf.buffer`), an uploaded file, or a project's AOI. Multiple shapes are merged with `turf.union`.
  2. POST to `generate` or `quick-report/generate` and receive a `job_id`.
  3. Poll `status` once a second, up to 900 polls (about 15 minutes). The UI gives up after 5 consecutive failures.
  4. GET `result` to download the PDF.
  - Reports are PDF only. The quick report drops external, uploaded and non-PostGIS layers and returns the number dropped as `skipped`.
- **Project lifecycle** (from the help page).
  - Create a project with a title, description and AOI. It is queued, and a background job produces a PDF report, a Shapefile and a KMZ.
  - Status moves through Queued, In progress, Complete and Error. Failed projects can be retried.
  - Revise AOI creates a new revision with its own status. History is kept.
  - Users can upload their own documents: PDFs, Office files and images.
  - Sharing: search for users by name, username or email and grant Viewer or Editor access. Ownership can be transferred.
  - The projects page has four tabs: My Projects, Shared with Me, Report Templates and Saved Maps.
- **Report templates** are made of sections. Each section is tied to one layer, with chosen fields, filters and PDF styling (fill, outline, width). A template must be set to **Active** before it can be used.

### 5.3 Still unknown until logged in

- **Session details:** the cookie name and lifetime, whether Flask-Login adds a `remember_token`, and whether there is a gate for accounts that have not yet accepted the Terms.
- **The full `/projects/*` API:** the project list with status, revisions, download URLs for the PDF/SHP/KMZ outputs, document upload and delete, sharing and user search, ownership transfer, and creating, updating and deleting templates. None of this appears in the public JS.
- **Report jobs:** status values other than `done` and `error`, how long jobs are kept, and limits on AOI area, layer count and request rate.
- **Layer visibility:** whether a normal account sees any secure layers, or more than 140 layers in `/explore/` or `/ogc/layers`.
- **Auth on POST-only endpoints:** whether `make-map`, `upload-file-layer`, `upload-aoi`, `/ogc/identify` and `/ogc/geometry` require login, and whether POSTs without a session get a 302 or a JSON 401/403.
- **Downloads:** whether the 17 blocked layers become downloadable after login.

---

## 6. Auth, session, CSRF and platform notes

- **Stack.** Apache 2.4.58 (Ubuntu) reverse-proxies to gunicorn running Flask (Werkzeug). Map services are MapServer via MapScript on PostGIS. TLS 1.3 only; ALPN offers http/1.1 only. The certificate is from Let's Encrypt, valid 2026-10-22 to 2027-01-20 (renewed about every 90 days).
- **Login.** `POST /auth/login` with `Content-Type: application/json` and body `{"username": <username or email>, "password": ...}`.
  - Success returns `{status:'success'}` and sets the `session` cookie. Failure returns `{error}`. Both are inferred.
  - `GET /auth/login` returns 405, so a browser following a `next=` redirect lands on a 405 page. Login only happens through the modal on each page.
- **Other auth endpoints.**
  - Logout: `POST /auth/logout` with a JSON content type and an empty body.
  - Password reset: `POST /auth/reset_email {identifier}`.
  - Registration: `POST /auth/register` with JSON `{username, email, password, first_name, last_name, organization, phone_number, fax_number, time_zone, address, address_line_2, city, state_province, zip_code}`. The password needs at least 8 characters, a number and a special character. After registering, the user verifies their email and then accepts the Terms.
- **Session cookie.** Flask's itsdangerous-signed client-side session: `session=<payload>.<ts>.<sig>; HttpOnly; Path=/`.
  - It has **no Secure flag, no SameSite and no Expires**, so it lasts for the browser session.
  - It is set only when something writes to the session, for example a flash message on a redirect.
- **CSRF.** None found. There are no hidden token inputs, meta tags or headers on the home, explore, data, signup or projects pages. A plain cookie jar should be enough.
- **Detecting a lost session.**
  - Protected GET routes return `302 → /auth/login?next=...`, including the JSON API routes.
  - `/projects/` returns **200** with a "must be logged in" message in the body.
  - The client should call APIs with `allow_redirects=False`, treat a 302 to `/auth/login` as an expired session, log in again and retry once.
- **Redirect and scheme bugs.** Several things point at **http://**: strict-slash 308 redirects, every OGC self-reference (capabilities OnlineResource, DescribeLayer, WFS next links, the URLs in `/ogc/layers`) and the `/cms/about` redirect. Apache then 301s to https.
  - Request canonical https URLs with a trailing slash, and rewrite any http:// URLs.
  - A POST must never follow the 308 → http → 301 chain, because the 301 turns it into a GET.
- **Error formats.**
  - Werkzeug HTML: `<title>404 Not Found</title>`, 405, or 400 with a `<p>` message. Unknown routes return HTML even when `Accept: application/json` is sent.
  - JSON `{"error": "..."}` from the OGC and API blueprints.
  - Edge cases: WFS returns 200 with a `Status: 400` body; WMS returns `Content-Type: None` with no parameters; oversize WMS images and GetFeatureInfo return a Flask 500 HTML page.
  - A misleading one: `GET /data/create` and `GET /data/upload_image` return 400 "Missing group_id or id parameter". They fall through to the `/data/<slug>` group-page route, so this is not an auth signal. `/data/update/<id>` and `/data/delete/<id>` return 404 (dead code).
- **CORS.** Only MVT tiles send `Access-Control-Allow-Origin: *`. OPTIONS gets Flask's automatic `Allow` response with no CORS headers. This does not matter for a server-side MCP client.
- **Caching.**
  - HTML pages send no cache headers and `Vary: Cookie,Accept-Encoding`.
  - Static files are cached for 1 year and versioned with `?v=<mtime>`. For example, `main.css?v=1789653050` dates the last deploy to 2026-09-17, so this value is a cheap redeploy signal.
  - MVT tiles are cached for 1 hour. WMS responses send no cache headers.
  - Downloads claim a 1-year cache but are regenerated on every request.
- **Compression.** gzip only. HTML and CSS are compressed (`/explore/` shrinks to about 13%). JSON responses are **not** compressed, even when requested.
- **Performance.** Typical responses take 0.06–0.55 s. HTML and API routes stall for 4–5.6 s from time to time. Use a 30-second timeout and retry idempotent GETs with backoff.
- **Rate limits and security headers.** No 429 responses, no rate-limit headers, no WAF or CDN, no User-Agent filtering. No HSTS, CSP, X-Frame-Options or X-Content-Type-Options. The client should limit itself to about one request per second.
- **Front-end dependencies.**
  - OpenLayers 8.2.0, DOMPurify 3.0.6 and Turf 6.5.0 from jsdelivr.
  - `@mapbox/shp-write@latest` from unpkg, which is **not pinned** to a version.
  - Google Fonts (Inter) and Material Icons.
  - 8 Esri ArcGIS Online basemap services, shown as 7 basemaps: satellite hybrid, terrain, topo (the default), streets, light gray, NatGeo and OSM.
  - The initial view is centred at (-105.8701, 34.5199) at zoom 7.
  - No analytics.

---

## 7. Terms of use and constraints on automated access

Quotes from `/terms` ("Terms & Conditions", observed with status 200):

- Acceptance by visiting: *"By visiting this website, you are accepting the policies and practices described in this Disclaimer Notice below. Please note that this Disclaimer is subject to change without notice."*
- **Redistribution:** *"Under no circumstances are data to be distributed in any fashion to outside parties, please refer all requests for the data to original owner/creator of the data resource as reflected in the metadata."*
- Ownership: *"These data are a product and property of NHNM and NHNM's data partners... These data are strictly "on loan" and should be considered "works in progress"."*
- Accuracy: *"The burden for determining fitness for use lies entirely with the user. Information in EnviroData-NM comes from a variety of different sources, with varying levels of certainty."*
- Currency: *"Information is added and changed periodically, and data may become out-of-date quickly. It is recommended that the user not let a significant period of time elapse between obtaining and using the information."*
- Not regulatory: *"does not constitute an official opinion by NHNM or our data partners, nor will it, by itself, meet any regulatory requirements."*
- *"These data should not be regarded as a substitute for on-site surveys required for environmental assessments."*
- *"Absence of evidence is NOT evidence of absence."*
- *"To ensure accurate application of data, tabular and narrative components must be evaluated in conjunction with spatial components. Failure to do so constitutes a misuse of the data."*
- Indemnity: *"Data users hereby agree to hold NHNM, its data partners, the University of New Mexico, and the State of New Mexico harmless..."*
- *"This site is not monitored by NHNM for any failure of performance, error, omission, defect, delay..."*

**Statements pointing the other way:**
- The homepage: *"Free — Public access, no license required"*.
- HB51, as quoted on `/cms/about/`: the database must be *"user-friendly, searchable and accessible to the public and state agencies and its primary services free of charge ... for the purpose of governmental transparency, inter-agency cooperation and information sharing"*.

**What the site does not have:**
- No clause on bots, scraping, APIs or rate limits.
- No license (Creative Commons or otherwise) and no attribution format.
- No `robots.txt`.
- No separate privacy policy, although the Terms refer to one.
- No API documentation and no developer contact.

Contact: NHNM, UNM Biology Dept., MSC03 2020, Albuquerque NM 87131-0001; (505) 277-3822; nhnm@unm.edu.

**What this means for the MCP server:**
1. Make it a **per-user, live proxy**. Do not mirror datasets, keep persistent dataset caches, or re-serve data to third parties. Hold tiles and capabilities only in short-lived memory caches.
2. **Attach disclaimers** to every data or report result: the data is "as is" and not regulatory; "Absence of evidence is NOT evidence of absence"; it is not a substitute for on-site surveys. Point users to the NMDGF Environmental Review Tool (nmert.org) for official project review.
3. **Return provenance and freshness:** the source links from the layer description and a `retrieved_at` timestamp. Never cache AirNow (332) or the NIFC layers (275, 276).
4. Be polite: about one request per second, a descriptive User-Agent, and limits on result size.
5. Before any shared or public deployment, ask NHNM whether proxying counts as "distribution" and what request rate is acceptable.
6. Take credentials from environment variables or a secret store, never from tool arguments or logs. Keep the session in memory only.
7. Never read, cache or show the signup page's `existingUsernames` list. Recommend reporting it to the operators.

---

## 8. Candidate MCP tool and resource design

### 8.1 Shared client infrastructure

- **`EnviroDataClient`**, an httpx or requests session with base URL `https://envirodata-nm.unm.edu`. It should:
  - throttle with a token bucket at about one request per second;
  - use a 30-second timeout and send `Accept-Encoding: gzip`;
  - retry GETs only, with backoff;
  - rewrite URLs to https with canonical trailing slashes;
  - call APIs with `allow_redirects=False`.
- **Error normalizer.** Handles Werkzeug HTML, JSON `{error}`, a 302 to login, the WFS `Status: 400` body and `Content-Type: None`.
- **Catalog cache.**
  - Built from `/ogc/layers`, `/explore/`, the `/data/` `SEARCH_INDEX` and the 6 root group pages (for downloadability).
  - Merged into one record per layer: `{id, name, title, group_path[], category, geometry_type, unique_column, style, description_html, description_text, source_links[], inferred_agency, downloadable, in_ui, is_test}`. The `/explore/` page supplies ids, names, titles, group paths, styles, descriptions and opacity.
  - Refreshed when the `main.css?v=` value changes, or after about 24 hours.
  - Holds metadata only, never data.
- **Coordinate helpers** that convert between lon,lat and lat,lon order, plus a GML-to-GeoJSON converter.
- **Disclaimer and provenance middleware** applied to every data result.

### 8.2 MCP resources (read-only, public)

| Resource URI | Content | Source |
|---|---|---|
| `envirodata://catalog/layers` | The merged 140-layer catalog; an optional flag includes the 12 hidden tables | `/ogc/layers`, `/explore/`, `/data/` |
| `envirodata://catalog/categories` | 6 categories and 61 groups, with descriptions | `/explore/` group tree |
| `envirodata://layer/{id_or_name}` | Full metadata for one layer | catalog plus WMS capabilities |
| `envirodata://site/terms` | Disclaimer and terms excerpts | `/terms` |
| `envirodata://site/about` | HB51 mandate, maintainer, contacts, agencies | `/cms/about/`, `/admin/agency-links-home` |
| `envirodata://site/help/{section}` | User-guide sections | `/help` |

### 8.3 Public tools (no login)

| Tool | Inputs | Output | Backing endpoint(s) |
|---|---|---|---|
| `list_layers` | `category?`, `group?`, `agency?`, `geometry_type?`, `downloadable?`, `search?`, `include_hidden=false` | `[{id, name, title, group_path, geometry_type, agency, downloadable}]` | cached catalog |
| `search_layers` | `query` (topic text) | ranked layers and groups with snippets | `SEARCH_INDEX` plus descriptions |
| `get_layer_info` | `layer` (id or name) | metadata, provenance links, style and legend classes, extent, endpoints, fields with aliases, feature count | catalog; WMS GetCapabilities; `/ogc/attributes?limit=1`; WFS DescribeFeatureType |
| `query_features` | `layer`, `filters[] {field, operator, value}`, `logic`, `bbox?` (lon/lat), `aoi_geojson?`, `order_by?`, `order_dir?`, `limit<=500`, `offset` | `{total_count, rows[]}` keyed by alias and raw name | `GET /ogc/attributes/{layer}`; validate filters locally because bad ones are ignored |
| `count_features` | `layer`, `filters?`, `bbox?`, `aoi?` | integer | `/ogc/attributes?limit=1` (total_count) or WFS `RESULTTYPE=hits` |
| `get_field_values` | `layer`, `field`, `bbox?`, `aoi?` | `{values[], truncated}` | `/ogc/attributes/{layer}/values` |
| `get_features_geojson` | `layer`, `bbox` (required) or `ids`, `properties?`, `count<=1000` | GeoJSON FeatureCollection | WFS 2.0 GetFeature with COUNT; convert GML to GeoJSON and fix axis order |
| `what_is_here` | `lon`, `lat`, `layers[]` or a category, `buffer_m=50` | matching rows per layer | throttled GET `/ogc/attributes?bbox=<buffered box>` per layer; optionally POST `/ogc/identify` if it proves to work anonymously |
| `area_summary` | `aoi_geojson` or a point plus `buffer_ft`, `layers[]` | per-layer counts and the top N rows | `/ogc/attributes?aoi_coordinates=`; a read-only stand-in for a quick report |
| `geocode_place` | `q` | `[{name, class, county, lon, lat, bbox}]` | `/explore/api/placename-search` |
| `render_map` | `layers[]`, `bbox`, `width/height<=2048`, `format=png` | image, with a warning for layers that render blank | WMS GetMap per layer |
| `get_legend` | `layer` | PNG, or a text legend built from the style JSON | GetLegendGraphic (`SLD_VERSION=1.1.0`) and style JSON |
| `get_download_link` / `download_layer` | `layer_id`, `format=geojson\|gpkg\|kml\|shp`, `max_bytes` | URL, or the file itself for small layers | `/data/download/layer/{id}`; check downloadability in the catalog first (blocked layers return 403); do not send HEAD |
| `get_saved_map` | `uuid` | map state with the layer list resolved | `/projects/api/saved-maps/by-uuid/{uuid}`; whether it needs auth is still to be confirmed |
| `get_site_info` | none | mandate, maintainer, contacts, disclaimers, agencies | static resources |

### 8.4 Authenticated tools (need the user's session)

Tools that change state are marked, and they should ask the user to confirm before running.

| Tool | Changes state? | Inputs | Output | Backing endpoint(s) |
|---|---|---|---|---|
| `login` / `logout` (internal, automatic) | session only | credentials from environment variables | session | POST `/auth/login`, `/auth/logout` |
| `list_projects` | no | none | `[{id, title, ...}]` | GET `/explore/api/user-projects`, plus `/projects/*` lists once discovered |
| `get_project` | no | `project_id` | metadata and AOI GeoJSON; status, revisions and outputs once discovered | GET `/projects/{id}/detail` |
| `list_report_templates` | no | none | `[{id, name, section_count, description, is_own}]` | GET `/explore/api/reports` |
| `generate_report` | **yes**, creates a server job | `template_id`, plus `aoi_geojson`, a point or line with `buffer_ft`, or a `project_id` | progress via MCP progress notifications, then the PDF path | POST `/explore/api/reports/{id}/generate`, poll `.../jobs/{job}/status`, GET `.../result` |
| `quick_report` | **yes**, creates a job | `layer_ids[]`, AOI | as above, plus the `skipped` count | POST `/explore/api/quick-report/generate` |
| `get_report_job` | no | `job_id` | status and progress, or the PDF | GET status and result |
| `list_saved_maps` | no | none | saved maps | GET `/projects/api/saved-maps` |
| `save_map_view` | **yes** | `name`, `center`, `zoom`, `basemap`, `layers[]` | `{uuid, share_url}` | POST `/projects/api/saved-maps` |
| `create_project` | **yes**, creates a project and a background job | `title`, `description`, `geometries[]` | `project_id` | POST `/projects/create` |
| `parse_aoi_file` | **yes**, uploads a file and creates a temp token | local file path | polygon GeoJSON | POST `/projects/upload-aoi`, plus `/layer` |
| `attach_file_to_project` | **yes** | `project_id`, `file`, `file_type` | ok or error | POST `/explore/api/add-file-to-project` |
| `save_report_template` | **yes** | `name`, `layer_ids` | `{report_id, edit_url}` | POST `/explore/api/quick-report/save` |
| `list_secure_layers` / `query_secure_layer` | no | `id`, `bbox` | GeoJSON | GET `/explore/api/secure-layer/{id}/geojson`; only if the account is admin, which is not expected |

**Left out of version 1 on purpose:**
- `make_map_pdf`: it needs a map PNG rendered in a browser.
- Session-only file-upload layers.
- Support tickets, signup and data-catalog admin.
- `external-service-check`: a server-side proxy to arbitrary URLs.
- Sharing and ownership transfer: add these only after the authenticated discovery, and only with explicit confirmation.

---

## 9. Open questions and the authenticated exploration checklist

### 9.1 Open questions

1. Does the redistribution clause apply to an MCP proxy? Are shared or public deployments allowed, and at what request rate? Ask NHNM.
2. Do POST `/ogc/identify` and POST `/ogc/geometry/<layer>` work anonymously? Do they need CSRF tokens or other headers? Is there a limit on the size of `ids`?
3. Are any of the 17 blocked downloads available after login? Are there size or time limits on large exports such as the wells, NHD catchments or PLSS layers?
4. Does a logged-in non-admin user see more layers (secure layers, or more than 140) in `/explore/` or `/ogc/layers`?
5. What are the session cookie's name and lifetime? Is there a remember-me cookie? Do POSTs without a session get a 302 or a JSON 401?
6. Is there a Terms-acceptance gate after signup, and does it redirect API calls?
7. What job status values exist, how long are jobs kept, and what are the server-side limits on AOI area and layer count?
8. What does the full `/projects/*` API look like: revisions, outputs, documents, sharing, templates?
9. Does `order_by` on `/ogc/attributes` take raw names or aliases? Does `filters` take aliases? Raw `county` was verified to work.
10. What is in `harvested_layers`, which seems to be the source of the "harvest service" layers? How often are the AirNow and NIFC layers refreshed on the server?
11. Do any `public_postgis` ids exist besides 1? No listing endpoint is known.
12. Is the 5-vs-6-vs-7 agency count intentional? What roles do HPD and PRC play?
13. Housekeeping: done. `docs/catalog/layers.json` is generated by `scripts/build_catalog.py`.

### 9.2 Checklist once credentials are available

**Ground rules:**
- Put credentials in environment variables (`ENVIRODATA_USERNAME`, `ENVIRODATA_PASSWORD`, loaded from the git-ignored `.env`), never on the command line or in logs.
- Keep the cookie jar in the scratchpad and delete it at the end.
- Stay at one request per second.
- Use `--max-redirs 0` and record every 302.
- Redact usernames and emails from anything saved.

**A. Log in.** This is the one POST needed. Providing credentials implies approval for it.

1. `POST /auth/login` with `Content-Type: application/json` and `{username, password}`. Record the status, the body, and every `Set-Cookie` with its flags: `session`, any `remember_token`, Secure, SameSite, Expires.
2. GET `/` and `/auth/profile`. Confirm the logged-in state and check for a Terms-acceptance redirect.

**B. Read-only GETs.**

3. `GET /explore/` and save it as `explore_auth.html`. Diff it against `x_explore.html`:
   - the layer count;
   - any `.secure-layer-checkbox` elements, with their `data-secure-layer-id`, `data-layer-name` and `data-geom-type`;
   - the report panel (`report-template-select`), the save-map form and the project dropdowns;
   - any new JS endpoints.
4. `GET /ogc/layers` with the session, and diff it against the anonymous result.
5. `GET /explore/api/user-projects`. Record the shape of the project list.
6. `GET /explore/api/reports`. Record the template list, including `is_own` and whether system or shared templates appear.
7. `GET /projects/` and save the HTML. Pull every fetch call and href out of its inline JS. Look for:
   - the tabs: My Projects, Shared with Me, Report Templates, Saved Maps;
   - project status fields;
   - revision, output and download URLs;
   - share, user search and transfer;
   - document upload and delete.
8. For one existing project, if there is one: `GET /projects/<id>/detail`, plus its HTML page if it has one. Record the output download URLs (PDF, SHP, KMZ) and the revision list. Download only small outputs.
9. For one existing template: `GET /projects/reports/<id>/edit`, HTML only, without saving. Extract the template-editor API from its JS.
10. `GET /projects/api/saved-maps` for the list, then `GET /projects/api/saved-maps/by-uuid/<uuid>` for one entry. Repeat the by-uuid request **without the cookie** to test whether share links are public.
11. If any secure layers appear, request one with `GET /explore/api/secure-layer/<id>/geojson?bbox=<small box>`. Record the schema only and do not keep sensitive data.
12. Test whether login unlocks a blocked download: a GET with a 0–0 Range on a small blocked layer such as 298, using the session.
13. `GET /data/` with the session, looking for admin-mode controls. This only matters if the account is admin.
14. Drop the cookie on purpose and record the 302/401/403 behaviour on the GET API routes, to tune session-expiry detection.

**C. Read-only in effect, but POST.** Get your approval first, since the survey so far was GET-only.

15. `POST /ogc/identify` with `{lon:-106.65, lat:35.08, buffer_meters:50, layers:["nm_counties_counties"]}`, both with and without the session.
16. `POST /ogc/geometry/air_facilities_major_title_v` with `{ids:[1,2]}`, both with and without the session.

**D. State-changing steps.** Only with your explicit go-ahead, one at a time, each with a cleanup plan.

17. `POST /explore/api/quick-report/generate` with a tiny AOI (about a 1000 ft buffer) and 1–2 small layers. This creates a server job. Poll the status until done, then GET the result. Record the status values, timing and PDF size.
18. `POST /explore/api/reports/<template_id>/generate` with the same small AOI, using an existing template.
19. `POST /projects/api/saved-maps` to create a test saved map named "mcp-test". Check whether the UI can delete it.
20. `POST /projects/create` for a small test project named "mcp-test" with one small polygon. This starts a background job producing PDF, SHP and KMZ. Watch the lifecycle, then delete the project if the UI allows it.
21. `POST /projects/upload-aoi` with a small GeoJSON polygon file. This only creates a temp token.
22. `POST /explore/api/add-file-to-project` to attach a small CSV to the test project.
23. `POST /explore/api/quick-report/save` to create a template named "mcp-test", then delete it.
24. Do not test the following without separate approval: sharing or ownership transfer, `make-map`, `upload-file-layer`, `/admin/create_issue`, `/auth/register`, `/auth/reset_email`, or any `/data/*` admin endpoint.
25. Finish with `POST /auth/logout` and delete the cookie jar.

---

### Artifacts

- `docs/catalog/layers.json`: metadata-only catalog of the 140 UI layers (id, table name, title, group path, geometry, style without embedded images, downloadability, description text, source links), plus the 61 groups, the 12 hidden OGC tables and the 17 download-blocked ids. Regenerate with `python3 -I scripts/build_catalog.py` (about 8 public GETs at 1 request per second).

---

## Addendum: completeness-critic findings

These came from a final pass that compared the saved pages with this report.

- **Admin dead code in `/data/`.** `x_data.html` references `/data/update/<id>`, `/data/delete/<id>`, `/data/update-icon/<id>`, `/data/list_uploads` and `/static/uploads/<file>` for editing catalog cards. The update and delete calls are commented out, and `/data/update/<id>` and `/data/delete/<id>` return 404. These are inferred admin features and are out of scope for the MCP server.
- **MVT zoom ceiling.** z=3 and z=6 tiles return 200. One z=17 request returned **500** `{"error":"Tile generation failed"}`; another capture returned 400 "Invalid zoom level". The UI caps vector tiles at `maxZoom: 16`, so the MCP server should too.
- **`/ogc/layers` nulls.** `harvested_layers` has `geometry: null`. Code reading the catalog must handle this.
- **CORS.** `/ogc/layers` sends no CORS headers even when an `Origin` is sent. That does not affect a server-side MCP client.
- **Explore JS `ogc_wfs` branch.** The map code can request WFS as JSON, which the server rejects, but no current layer uses that type, so the bug never shows.
- **Map tools are client-side.** Drawing (point, line, polygon, rectangle, circle, freehand, text), buffers, measurement, CSV and Shapefile export of attribute tables, and share links (`/explore/?map=<uuid>`) all run in the browser. Only the data calls behind them matter for the MCP server.

---

## Addendum: M1a verification results (observed 2026-12-02)

About 35 public requests, made one per second without logging in. Test layer: `air_facilities_major_title_v`, which has 136 features statewide.

| # | Question | Result |
|---|---|---|
| 1 | `order_by`: raw column name or alias? | **Both work.** `order_by=county` and `order_by=County` give the same order. The response echoes `order_by` and `order_dir`; when no order is sent the echo is `null`/`asc`. |
| 2 | `/ogc/identify` with several layers | Works. Response: `{"results": {<table>: [props]}}`. **Properties use raw column names, not aliases.** A layer with no hits is **left out** of `results`; a call with no hits at all returns `{"results": {}}`. |
| 3 | Placename `bbox` axis order | `[minLon, minLat, maxLon, maxLat]`. For a point feature the box has zero size. Results are grouped by feature class: `{groups:[{name, items:[{id, search, name, class, county, lon, lat, bbox}]}]}`. |
| 4 | `aoi_coordinates` with a hole | **A nested ring list `[outer, hole]` makes the server ignore the AOI completely without saying so**: it returned 136, the statewide total. The outer ring alone returned 43, and the hole alone 14. Send a single outer ring only, and validate it locally: a malformed AOI is silently ignored, just like a malformed filter. |
| 5 | Largest request line | gunicorn's `limit_request_line` is **4,094**. A 4,011-byte line returned 200. A 4,131-byte line returned **400 `text/html`** with the body "Request Line is too large (4131 &gt; 4094)". Keep the local budget at 4,000 bytes. |
| 6 | `ids_only` | **It obeys `limit`.** With `limit=5` it returned 5 ids and `truncated:true`. Without `limit` it returned 100 ids and `truncated:true`, out of 5,054 rows in that bbox. So it gives no full union count: page through it, or rely on per-part `total_count`. |
| 7 | Filters | Each case was checked against the matching total. `equals` Lea = 26 and `equals` Eddy = 24. An **OR** group of Lea and Eddy = **50**. `contains` "Ed" = 24. `greaterThan` on `objectid` = 135, whether the value is sent as a number or a string. `blank` with `value:null` = 0. `notBlank` with `value` left out or `""` = 136. **A display alias works as the field name** (`County` = 26). |
| 8 | `/values` with `bbox` or `aoi_coordinates` | **Both filter correctly.** A box over Lea and Eddy returned `["Eddy","Lea"]`, against 22 counties statewide. |
| 9 | Hidden table `epa_air_now_monitor_sites` | Queryable. `total_count` is 1,512, with 42 columns. |
| 10 | `column_aliases` structure | A dict mapping **raw name to alias**, for example `{"ai_name":"Facility Name","county":"County",...}`. It also contains `"geometry":"geometry"` and `"id":"edb_id"`. `display_columns` is a list parallel to `columns`, where `id` and `mvt_id` keep their raw names. **Rows are keyed by `display_columns`.** |
| 11 | `/ogc/geometry` encoding (M1b check) | **GeoJSON geometry objects in EPSG:4326, lon/lat**, with 7 decimal places. Polygon layers return a MultiPolygon. `id` matches the attribute row `id`, for example county 16. |

## Addendum: M1b verification results (observed 2026-12-02)

There were 15 public GET requests, sent one per second without logging in. Response bodies were not kept, only their status, headers, size and image dimensions.

| # | Question | Result |
|---|---|---|
| 12a | GetMap at a non-square size | **The size is honoured.** A 768×155 request (bbox -109,34 to -103,35, height from the aspect formula) returned a 768×155 RGBA PNG. A 512×764 request (bbox -104.9,31.9 to -102.9,34.4) returned 512×764. `nm_geology` at 768×155 returned a 216 KB image. Each responded in under 0.6 s. |
| 12b | GetMap of an empty view and of an invisible layer | **Pixels cannot tell them apart.** A tiny box with no facilities returned a fully transparent 256×320 PNG of 398 bytes. `nm_counties_counties` over a populated box was also fully transparent (541 bytes). Both had 0 non-transparent pixels. |
| 12c | GetMap with an inverted bbox (min > max) | **HTTP 500 `text/html`** (the Flask error page), not an OGC exception. Bounds must be validated locally. |
| 12d | GetLegendGraphic (`SLD_VERSION=1.1.0`, `STYLE=default`) | Returns a 200 `image/png`. `air_facilities_major_title_v` gave 76×20. **`nm_geology` gave 70×2662** (one swatch per geologic unit), so legend images need a size cap. `nm_counties_counties` returns a visible 76×20 swatch **although its map image is invisible**, so for invisible layers the legend is misleading. |
| 12e | Download response headers (layer 37: geojson, shp, gpkg, kml) | Each returned 200 with `Content-Disposition: attachment; filename=<table>.<ext>` (shp gives `<table>.zip`) and a `Content-Length`. There was no `Accept-Ranges` header in these responses, and no `Content-Encoding`. Content types: `application/json`, `application/zip`, `application/geopackage+sqlite3`, `application/vnd.google-earth.kml+xml; charset=utf-8`. Magic bytes match each format (`{`, `PK\x03\x04`, `SQLite format 3`, `<?xml`). Sizes were 62–136 KB, and each export took 0.1–0.4 s for this 136-feature layer. |
| 12f | Blocked download (298) | 403 `text/html`, 124 bytes. It has no `Content-Disposition` header. |
