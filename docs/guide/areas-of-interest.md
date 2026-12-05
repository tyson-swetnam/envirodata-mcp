# Areas of interest

An **area of interest (AOI)** limits a query to a place. `query_features`, `get_field_values`,
`summarize_area`, `render_map` and `generate_report` accept an `aoi` argument. Each AOI is a JSON object
whose `type` field selects its kind.

All coordinates are **WGS84 longitude, latitude**.

## Kinds of AOI

### `bbox`

A rectangle: `[minLon, minLat, maxLon, maxLat]`.

```json
{ "type": "bbox", "bbox": [-106.75, 35.00, -106.55, 35.20] }
```

### `point`

A point with a circular buffer. `buffer_ft` defaults to **1,000 ft** and can be 1–52,800 ft (10 miles).

```json
{ "type": "point", "lon": -106.6504, "lat": 35.0844, "buffer_ft": 2640 }
```

### `line`

A path with a corridor buffer on both sides, for example a pipeline, road or stream reach. Give at least
2 and at most 5,000 vertices. `buffer_ft` defaults to 1,000 ft.

```json
{
  "type": "line",
  "coordinates": [[-106.70, 35.05], [-106.65, 35.10], [-106.60, 35.12]],
  "buffer_ft": 500
}
```

### `geojson`

Any GeoJSON `Polygon`, `MultiPolygon`, `Feature` or `FeatureCollection`. Points and lines inside it need
`buffer_ft`.

```json
{
  "type": "geojson",
  "geometry": {
    "type": "Polygon",
    "coordinates": [[[-106.7, 35.0], [-106.6, 35.0], [-106.6, 35.1], [-106.7, 35.1], [-106.7, 35.0]]]
  }
}
```

### `file`

A local file inside the folder named by `ENVIRODATA_FILES_DIR`. Unless that variable is set, file AOIs are
off.

```json
{ "type": "file", "path": "parcels/site_boundary.geojson" }
```

| Format | Needs |
|---|---|
| `.geojson`, `.json` | Nothing extra |
| `.zip` (shapefile), `.gpkg`, `.kml`, `.kmz` | The `[files]` extra: `uv pip install -e '.[files]'` |

- `path` may be relative to `ENVIRODATA_FILES_DIR` or absolute, but after symlinks are resolved it must
  lie inside that folder.
- `layer` picks a layer in a multi-layer file, or a `.shp` inside a `.zip`.
- `buffer_ft` is needed when the file holds points or lines.
- Files can be at most **25 MB**. Archives can hold at most 1,000 entries and 200 MB uncompressed. They are
  read in place and never extracted.

### `project` (needs an account)

The AOI of one of your EnviroData-NM projects, from its latest revision. It costs one extra
authenticated request. The layer queries themselves stay anonymous.

```json
{ "type": "project", "project_id": 1234 }
```

Without a configured account this AOI is refused with `invalid_input`. See
[Account tools](account.md).

## Size limits

| Limit | Default | Configure with |
|---|---|---|
| Largest AOI for query tools | 25,000 km² | `ENVIRODATA_MAX_QUERY_AOI_KM2` |
| Largest AOI for `render_map` | 1,000,000 km² (statewide works) | fixed |
| Largest AOI for `generate_report` | 1,000 km² | `ENVIRODATA_MAX_REPORT_AOI_KM2` |
| Vertices | 5,000 | fixed |
| Separate parts | 10 | fixed |

An AOI that is too large gives `aoi_too_large`.

## How AOIs are prepared

The site receives AOIs in its request URLs, and URLs have a length limit. The server therefore prepares
each AOI before it sends it:

- **Holes are dropped.** Interior rings are removed, so the result is a superset of the area you gave.
  The result reports `holes_dropped` and a warning.
- **Detailed AOIs are simplified and expanded outward**, so that the simplified shape still covers the
  original. The result reports `simplified: true` and `tolerance_m`.
- **Swapped coordinates are rejected.** Input that looks like lat,lon inside New Mexico gives
  `invalid_input` instead of being silently swapped. Coordinates outside New Mexico are accepted with a
  warning.

## Multi-part AOIs

An AOI can have up to **10 separate parts**, for example a `MultiPolygon`, a `FeatureCollection` or a
shapefile with several parcels.

- **Close together.** When the parts' convex hull is at most 1.5 times their combined area, the hull is
  queried as one area. The result reports `aoi.method: "hull"` and `superset: true`.
- **Far apart.** Otherwise each part is queried on its own (`aoi.method: "per_part"`):
    - `query_features` pages with `cursor` / `next_cursor` instead of `offset`.
    - Rows carry `aoi_part`, and a feature that crosses two parts can appear once for each part
      (`may_repeat_across_parts`).
    - `total_count_by_part` is exact. `total_count` is the exact union when the parts hold at most 10,000
      features in total; otherwise it is an upper bound. `count_exactness` says which.

## The AOI summary

Every result for a tool that took an AOI includes an `aoi` summary:

| Field | Meaning |
|---|---|
| `kind` | The AOI type you gave |
| `area_km2` | Geodesic area of the prepared AOI |
| `parts` | Number of parts |
| `method` | `single`, `hull` or `per_part` |
| `superset` | `true` when the queried area is larger than the one you gave |
| `simplified`, `tolerance_m` | Whether and how much the shape was simplified |
| `holes_dropped` | Number of interior rings removed |
| `buffer_ft` | Buffer applied to points or lines |
| `bounds` | `[minLon, minLat, maxLon, maxLat]` |
