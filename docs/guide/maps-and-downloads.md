# Maps and downloads

## `render_map`: an overview picture

`render_map` draws 1–5 layers over an AOI and returns a PNG as MCP image content, so clients that show
images display it inline.

```json
{
  "layers": ["Counties", "Superfund Sites"],
  "aoi": { "type": "bbox", "bbox": [-109.05, 31.33, -103.00, 37.00] },
  "width": 1024,
  "draw_aoi": true,
  "include_server_legend": false
}
```

| Argument | Default | Meaning |
|---|---|---|
| `layers` | required | 1–5 layers, drawn in the order given: **the first is at the bottom** |
| `aoi` | required | Any [AOI](areas-of-interest.md). The extent can be up to 1,000,000 km², so statewide works |
| `width` | 768 | 64–2,048 pixels. The height follows the AOI's aspect ratio |
| `draw_aoi` | `true` | Draw the AOI outline (magenta) on top |
| `include_server_legend` | `false` | Also return the server's legend image for each layer (one extra request per layer) |

The map covers the AOI bounds plus 5% padding, in EPSG:4326 (lon/lat). Layers are drawn on white, with
no basemap.

!!! warning "These are not the web map's colours"

    Map images use the site's **default server styles**. The text legend from `get_layer_info`
    (`ui_legend`, the web map's symbology) does **not** describe them.

### Blank layers

Each layer in the result has a `status`:

| Status | Meaning |
|---|---|
| `drawn` | Visible pixels were drawn |
| `invisible` | The server's default style draws this layer with 0 opacity, so it never shows (for example counties and interstate highways). Also listed in `invisible_layers` |
| `no_visible_features` | The layer's image was fully transparent. Either the view is empty or the layer is unstyled; the pixels can't tell which. Also listed in `no_visible_features` |

With `include_server_legend: true`, the server's legend images follow the map as extra images. Tall ones
are cropped to 1,024 px a side (`legend_truncated: true`). An invisible layer's legend shows a swatch that
does not appear in the map.

## `download_layer`: official statewide files

### Link mode (default)

```json
{ "layer": "Superfund Sites", "format": "geojson" }
```

Returns the site's official download `url` for the whole statewide layer. `format` is `geojson`, `gpkg`,
`kml` or `shp`. Nothing is downloaded.

Some layers' downloads are disabled by the site. `get_layer_info` then shows `downloadable: false` and a
`blocked_reason`, and `download_layer` fails with `download_blocked`. For those data, contact
[nhnm@unm.edu](mailto:nhnm@unm.edu) or the original data owner named in the layer's description.

### Save mode

```json
{ "layer": "Superfund Sites", "format": "gpkg", "mode": "save", "max_mb": 50 }
```

Streams the file into `ENVIRODATA_DOWNLOAD_DIR` (default `~/EnviroData-NM/downloads`). The agent is told
to use save mode **only when you explicitly ask** to save the file.

- **Never overwrites.** If the name exists, `-1`, `-2` and so on are added.
- **Checked content.** The Content-Type and the file's magic bytes are checked against the format.
- **Size cap.** `max_mb` defaults to `ENVIRODATA_MAX_DOWNLOAD_MB` (100), which is also its upper bound
  (hard ceiling 1,024). The download stops once it passes the cap.
- **Provenance.** Each file gets a `<file>.provenance.json` sidecar with the source, retrieval time,
  SHA-256 and terms. The result returns `path`, `bytes`, `sha256` and `content_type`.
- **Quota.** At most **10 saves per hour**, shared by every server process on this computer and by
  `download_project_file` and report PDFs. Every attempt that reaches the site counts.

### The download folder

- It is created with mode 0700 on the first save.
- Its real path is resolved when the server starts. If it later resolves somewhere else (for example
  because a symlink was re-pointed), saving is refused.
- Saved files are for your own use. Don't redistribute them; see [Data use and Terms](../about/data-terms.md).

## `get_saved_map`: open a share link

```json
{ "uuid": "https://envirodata-nm.unm.edu/explore/?map=0f8c2c7e-1234-4cde-9abc-0123456789ab" }
```

Accepts a saved-map share link or its bare UUID and returns the view: `center`, `zoom`, `basemap`, the
`visible_layers` with their titles (and whether each is in the catalog), `hidden_layer_count` and the
`share_url`. Only EnviroData-NM links are accepted; anything else gives `unsafe_url`. The map's name is
returned under `untrusted_text`.

With an account configured, if the site redirects the anonymous request to its login page,
`get_saved_map` retries once with your account.

To **create** or **delete** saved maps, see the [write tools](write-tools.md).
