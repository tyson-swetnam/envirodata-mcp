# Finding layers

EnviroData-NM publishes more than a hundred map layers in a group tree. The server loads the layer
**metadata** (titles, groups, descriptions, sources, styles) from the site when it is first needed and
keeps it in memory. No data rows are cached.

## Categories

Every layer belongs to one of six root categories:

| Category | Examples of what it contains |
|---|---|
| `Environmental Quality` | Air permits, water quality, discharge permits, contaminated sites, mining |
| `Ecosystem Conservation and Restoration` | Crucial habitat (CHAT), critical habitat, outstanding waters, restoration projects |
| `Wetlands, Forests, and Ecosystems` | Riparian habitat maps, wetlands inventory, hydrography, fire activity |
| `Community Health` | Population, poverty, health disparity and socio-economic indicators |
| `Energy Development` | Oil and gas wells and facilities, State Land Office leases, renewable energy, transmission |
| `Reference` | Boundaries, places, transportation, PLSS, soils, geology, land cover, ecoregions |

The category list is fixed in code. When the catalog loads, it is checked against the site's root groups,
and any mismatch is reported in `meta.warnings`.

## Layer references

Wherever a tool takes a `layer` (or a list of `layers`), you can give any of:

- the **numeric layer id** used by the web map, for example `71`
- the **table name**, for example `nm_counties_counties`
- the **exact title**, case-insensitive, for example `"Counties"`

`search_layers` returns both the id and the table name.

## `search_layers`

Searches the cached catalog by free text and filters. It makes no data requests.

```json
{
  "query": "wetlands",
  "category": "Wetlands, Forests, and Ecosystems",
  "geometry": "polygon",
  "downloadable": true,
  "limit": 20
}
```

| Argument | Meaning |
|---|---|
| `query` | Free text matched against titles, table names, group paths and descriptions (≤ 200 chars) |
| `category` | One of the six categories |
| `group` | Substring of the group path, for example `"Air Quality"` |
| `geometry` | `point`, `line` or `polygon` |
| `downloadable` | Only layers the site allows downloading (or not) |
| `limit` | 1–100, default 20 |

Each hit includes `id`, `name`, `title`, `category`, `group_path`, `geometry_class`, `downloadable`,
`hidden`, `queryable`, a relevance `score` and a short `snippet`.

## `get_layer_info`

Returns everything about one layer:

- **Identity:** `id`, `name`, `title`, `category`, `group_path`
- **Geometry:** `geometry_class`, `geometry_type`, `srid`, `unique_column`
- **Description and sources:** `description`, `source_links`, `inferred_agency` (approximate)
- **Fields:** `fields` (raw `name` and display `alias`), `default_fields`, `rows_keyed_by`
- **Live count:** `feature_count`
- **Legend:** `ui_legend`, the web map's symbology as text classes
- **Download:** `downloadable`, `download_formats`, and `blocked_reason` when the site blocks downloads
- **Notes:** `volatile` and `cadence_note` for layers that change often (for example current wildfires),
  and `personal_data_note` for layers that may name private individuals

Turn off the parts you don't need with `include_fields`, `include_count` and `include_legend`. The
count and field lookups each cost a live request.

!!! tip "Use raw field names"

    Filters accept either raw names or aliases, but raw names (from `fields[].name`) are unambiguous.

## Hidden tables

The site's OGC service exposes nine tables that the web map does not show. They are off by default. Set
`ENVIRODATA_ENABLE_HIDDEN_TABLES=1` to expose them. No tool argument can turn them on.

## Catalog resources

MCP clients that support resources can read the catalog directly, without a tool call:

- `envirodata://catalog/layers`: a compact list of all layers
- `envirodata://catalog/groups`: the group tree
- `envirodata://layer/{id_or_name}`: one layer's full metadata, without live lookups

See [Resources](../reference/resources.md).
