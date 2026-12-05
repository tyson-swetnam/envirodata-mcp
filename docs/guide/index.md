# User guide

This guide explains each capability in depth: what the tools do, the limits they enforce and how to read
what they return.

| Page | Covers |
|---|---|
| [Finding layers](finding-layers.md) | The catalog, categories, `search_layers`, `get_layer_info` and layer references |
| [Areas of interest](areas-of-interest.md) | Bounding boxes, points, lines, GeoJSON, files, projects, multi-part AOIs, simplification |
| [Querying features](querying.md) | `query_features`, filters, paging, geometry output, `get_field_values`, `identify_point`, `summarize_area`, `geocode_place` |
| [Maps and downloads](maps-and-downloads.md) | `render_map`, `download_layer`, saved maps, the download folder and quotas |
| [Reading results](results.md) | The result envelope: caveat, `meta`, provenance, truncation, errors |
| [Account tools](account.md) | Credentials, the five read-only account tools, privacy |
| [Write tools](write-tools.md) | The opt-in write tier, two-phase confirmation, quotas, audit log |

## Which tool when

| You want to… | Use |
|---|---|
| Find a layer you don't know the name of | `search_layers`, then `get_layer_info` |
| Know what is **at a point** | `identify_point` (up to 35 layers in one request) |
| Know what is **within a distance**, across layers | `summarize_area` (up to 20 layers, about 1 s each) |
| List or count the features of **one** layer | `query_features` (`limit: 0` = count only) |
| See the distinct values of a field, to build filters | `get_field_values` |
| Turn a place name or DMS text into coordinates | `geocode_place` |
| Get a picture of up to 5 layers | `render_map` |
| Get a whole statewide file | `download_layer` |
| Open a saved-map share link | `get_saved_map` |
| Check the account and enabled tiers | `whoami` |
