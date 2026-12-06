# Quickstart

These examples show what to ask and which tools the agent typically calls. You don't call the tools
yourself; the agent picks them. The JSON arguments show what it sends, so you can recognise the calls in
your client's tool log.

!!! info "Coordinates are always lon,lat"

    Every coordinate in this server is **longitude first**, as in GeoJSON. Albuquerque is roughly
    `[-106.65, 35.08]`. Input that looks like lat,lon inside New Mexico is rejected, never swapped silently.

## 1. What is at this point?

> *Which county, watershed and ecoregion is Taos Ski Valley in?*

The agent turns the name into coordinates:

```json title="geocode_place"
{ "query": "Taos Ski Valley" }
```

Then it asks which features contain that point:

```json title="identify_point"
{
  "lon": -105.45,
  "lat": 36.60,
  "layers": ["Counties", "Watersheds (HUC8)", "Ecoregions - Omernik Level 4"]
}
```

`identify_point` checks up to 35 layers in one request. Layers can be given as a numeric layer id, a
table name or an exact title (case-insensitive), or you can pass a `category` instead.

## 2. Screen an area

> *What permitted facilities, contaminated sites and impaired streams are within half a mile of
> 35.0844 N, 106.6504 W?*

```json title="summarize_area"
{
  "aoi": { "type": "point", "lon": -106.6504, "lat": 35.0844, "buffer_ft": 2640 },
  "layers": ["Superfund Sites", "Brownfields", "Hazardous Waste Facilities",
             "Active NPDES Permits", "Impaired Streams 2026"],
  "rows_per_layer": 3
}
```

`summarize_area` counts the features of each layer inside the area (at most 20 layers, about one second
per layer) and returns a few rows from each. Layers with no hits are only listed by name in
`zero_count_layers`, unless you set `include_zero: true`. When any layer has no hits, the result includes
an `absence_note`: no records here does **not** mean none exist.

## 3. Find the right layer

> *Is there a layer of orphaned oil and gas wells? What fields does it have?*

```json title="search_layers"
{ "query": "orphaned wells", "category": "Energy Development" }
```

```json title="get_layer_info"
{ "layer": "Orphaned Oil and Gas Wells (2022)" }
```

`get_layer_info` returns the description, original sources, field names with display aliases, the
current feature count, the web map's legend and whether the layer can be downloaded.

## 4. Count and list features

> *How many active oil and gas wells are there in Eddy County? List the first ten.*

The agent looks up the county field and its exact values first:

```json title="get_field_values"
{ "layer": "Active Oil and Gas Wells", "field": "<county field from get_layer_info>" }
```

Then it queries with a filter:

```json title="query_features"
{
  "layer": "Active Oil and Gas Wells",
  "filters": [{ "field": "<county field>", "operator": "equals", "value": "Eddy" }],
  "limit": 10
}
```

The result has `total_count` and one page of `rows`. Use `limit: 0` for a count only, and `next_offset`
to get the next page.

## 5. Draw a map

> *Show me wetlands and streams around Bosque del Apache.*

```json title="render_map"
{
  "layers": ["NWI Polygons", "Streams"],
  "aoi": { "type": "bbox", "bbox": [-106.95, 33.70, -106.80, 33.90] },
  "width": 768
}
```

You get back a PNG. It uses the site's **default server styles, not the web map's colours**, and has no
basemap. See [Maps and downloads](../guide/maps-and-downloads.md).

## 6. Get the official file

> *Give me the download link for the statewide Superfund Sites layer as a GeoPackage.*

```json title="download_layer"
{ "layer": "Superfund Sites", "format": "gpkg" }
```

This returns the official download **link**. Only when you explicitly ask to save the file does the agent
use `"mode": "save"`, which writes it into `ENVIRODATA_DOWNLOAD_DIR` along with a provenance sidecar.

## Tips for good answers

- **Name the place or give coordinates.** The agent geocodes place names through GNIS.
- **Say "within N feet/miles".** That becomes a buffered `point` or `line` AOI.
- **Ask for counts first** on big layers, then for rows.
- **Keep the caveat.** Results carry a one-line caveat, the retrieval time and the source. Keep them with
  any answer you share.
- **Use the official tool for regulatory work.** For official project review, use the NMDGF
  Environmental Review Tool ([nmert.org](https://nmert.org)).

## Next steps

- [User guide](../guide/index.md): each capability in depth
- [Tool reference](../reference/tools.md): every parameter
