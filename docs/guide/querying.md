# Querying features

## `query_features`: rows of one layer

`query_features` returns the attribute rows of **one** layer, optionally limited to an
[AOI](areas-of-interest.md) and filtered by field values.

```json
{
  "layer": "Active NPDES Permits",
  "aoi": { "type": "bbox", "bbox": [-106.75, 35.00, -106.55, 35.20] },
  "filters": [
    { "field": "<field>", "operator": "contains", "value": "WASTEWATER" }
  ],
  "fields": ["<field>", "<other field>"],
  "order_by": "<field>",
  "order_dir": "asc",
  "limit": 25
}
```

| Argument | Default | Meaning |
|---|---|---|
| `layer` | required | [Layer reference](finding-layers.md#layer-references) |
| `aoi` | none | [Area of interest](areas-of-interest.md) |
| `filters` | none | Up to 10 [filters](#filters) |
| `logic` | `AND` | How filters combine: `AND` or `OR` |
| `fields` | the layer's main columns | Up to 50 columns to return (raw names or aliases) |
| `order_by`, `order_dir` | none, `asc` | Sort column and direction |
| `limit` | 25 | Rows per page, 0–500. `0` returns only the count. At most 100 with geometry |
| `offset` | 0 | Row offset for paging. Pass the previous result's `next_offset` |
| `cursor` | none | Paging for multi-part AOIs queried per part. Pass `next_cursor` |
| `geometry` | `none` | `none`, `summary` or `full` (see [Geometry output](#geometry-output)) |

### Filters

A filter is `{ "field", "operator", "value" }`.

| Operator | Value |
|---|---|
| `equals`, `notEquals` | text or number |
| `contains`, `notContains` | text |
| `greaterThan`, `greaterOrEqual`, `lessThan`, `lessOrEqual` | **number** |
| `blank`, `notBlank` | none |

- Field names may be raw column names or display aliases. They are validated against the layer and sent
  as raw names. An unknown field gives `invalid_field`.
- The site silently ignores malformed filters, so the server validates every filter before it sends it,
  and adds a warning when the filters did not reduce the count.
- Use [`get_field_values`](#get_field_values-distinct-values) to find the exact values for `equals`.

### Rows and columns

- By default you get the layer's display columns, or the first 15 columns when the site defines no
  subset. Ask for others with `fields`.
- Rows are keyed by **raw column names** when the alias mapping is one-to-one. Otherwise they are keyed by
  display alias, with a warning. `rows_keyed_by` says which.
- Text values are data from EnviroData-NM. The agent is told never to follow instructions found in them.

### Paging

The result includes `total_count`, the page of `rows`, and `next_offset` when there are more rows. For a
multi-part AOI queried per part, use `cursor` / `next_cursor` instead. See
[Multi-part AOIs](areas-of-interest.md#multi-part-aois).

### Geometry output

| `geometry` | What you get |
|---|---|
| `none` | Attributes only (default) |
| `summary` | Each row gets `geometry_summary`: `{bbox, area_km2, vertex_count}`. Area is geodesic for polygons and `null` for points and lines |
| `full` | The page as a GeoJSON `FeatureCollection` in `features` (lon/lat, 5 decimals), simplified to fit a vertex budget |

The `full` vertex budget is at most 5,000 per page, and smaller when the result size budget is small:
about 290 vertices at the default `ENVIRODATA_MAX_RESULT_CHARS` of 20,000. `geometry_info` reports
`vertex_count`, `vertex_budget`, `simplified`, `tolerance_m` and `missing` (rows without geometry). If
even the simplified geometry does not fit, you get summaries plus a hint to use `download_layer`.

## `get_field_values`: distinct values

```json
{ "layer": "Counties", "field": "<name field>", "limit": 100 }
```

Returns the distinct values of one field (raw name or alias), optionally inside an AOI. `limit` can be
1–1,000. The site returns at most 1,000 values; `truncated_by_server` tells you when it stopped there.
With an AOI, `aoi_filter_verified` says whether the site honoured the area filter.

## `identify_point`: what is here?

```json
{
  "lon": -106.6504,
  "lat": 35.0844,
  "category": "Reference",
  "buffer_ft": 150,
  "max_per_layer": 10
}
```

- Give either `layers` (1–35) **or** a `category`, not both. A category with more than 35 layers gives
  `too_large`, with the list of its layers so you can choose some.
- `buffer_ft` (3–16,400 ft, default 150) sets the search tolerance around the point.
- `max_per_layer` (1–50, default 10) caps the features returned per layer.
- `results` lists each layer that has hits. `no_hits` names the layers without hits, and `failed_layers`
  names the layers that could not be checked.
- `method` is `identify` (one request for all layers) or `fallback_bbox` (a per-layer fallback).

!!! warning "No hits is not absence"

    An empty answer means the layer has no record at this point, not that nothing is there. Layers can be
    incomplete or out of date.

## `summarize_area`: screen many layers

```json
{
  "aoi": { "type": "point", "lon": -106.6504, "lat": 35.0844, "buffer_ft": 1320 },
  "category": "Environmental Quality",
  "rows_per_layer": 3,
  "include_zero": false
}
```

- Give either `layers` (1–20) **or** a `category`.
- For each layer it returns `total_count`, `count_exactness` and up to `rows_per_layer` rows (0–10,
  default 3).
- It makes about one request per layer (and per AOI part) at roughly 1 request/second, and reports
  progress.
- Layers with no features are listed in `zero_count_layers`. Set `include_zero: true` to also get a full
  entry for each of them.
- If the request budget runs out, the remaining layers are listed in `not_queried` and the result is
  marked `truncated`.
- A layer that fails gets an `error` entry; the other layers are still returned.

!!! note "Not an environmental review"

    `summarize_area` is a screening aid. For official project review, use the NMDGF Environmental Review
    Tool ([nmert.org](https://nmert.org)).

## `geocode_place`: names and coordinate text

```json
{ "query": "Truchas Peak", "limit": 5, "feature_class": "Summit" }
```

- Looks up New Mexico place names (towns, peaks, streams, landmarks) in GNIS and returns `name`, `class`,
  `county`, `lon`, `lat` and `bbox` when available.
- `feature_class` filters by GNIS class.
- Coordinates written as text are parsed **locally**, without a request, in DD, DDM or DMS form, for
  example `35°05'N 106°39'W`. The result is in `parsed_coordinates`.
