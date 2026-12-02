# envirodata-mcp

A single-user [MCP](https://modelcontextprotocol.io) server (stdio) that lets an LLM agent find, query and
screen the New Mexico environmental map layers of
[EnviroData-NM](https://envirodata-nm.unm.edu) (Natural Heritage New Mexico, UNM).

- **Live, per-user proxy.** Every data result comes from a live request made for that tool call. No rows,
  features, images or files are cached or mirrored; only layer metadata is held in memory.
- **Polite client.** About 1 request per second, shared by every local server process, a request budget per
  tool call, retries only for safe requests, and a descriptive User-Agent.
- **Read-only.** This version (milestone M1a) offers public, read-only tools only. No account is needed.

The design is in [`docs/mcp-design.md`](docs/mcp-design.md); site facts are in
[`docs/evaluation.md`](docs/evaluation.md) and [`docs/evaluation-authenticated.md`](docs/evaluation-authenticated.md).

## Terms and disclaimer

EnviroData-NM data are provided "as is" and "on loan" by NHNM and its data partners. They are not
regulatory, may be out of date, and **absence of evidence is not evidence of absence**. The site's Terms say:
*"Under no circumstances are data to be distributed in any fashion to outside parties"*
(<https://envirodata-nm.unm.edu/terms>).

Every data result from this server carries a one-line `caveat`, the full `meta.disclaimer`, `meta.terms_url`,
provenance (layer, original source links) and `meta.retrieved_at`. When nothing is found, an `absence_note`
is added. Please keep the caveat with any answer you share, do not redistribute the data, and refer data
requests to the original data owner. For official project review use the NMDGF Environmental Review Tool
(nmert.org).

**Not for publication.** This package is not published to PyPI and the repository should stay private until
NHNM answers whether a per-user proxy, a public repository or a package is acceptable (design §13.2).

## Install

Requires Python ≥ 3.11 and [uv](https://docs.astral.sh/uv/).

```bash
git clone <private-url> envirodata-mcp
cd envirodata-mcp
uv venv && uv pip install -e '.[dev]'
uv run pytest -q          # unit tests (no network)
uv run ruff check
```

## Client configuration

Add the server to your MCP client (Claude Desktop, Claude Code, ...). Flags go in the `env` block, which is
the server's real process environment. Use an **absolute path**:

```json
{
  "mcpServers": {
    "envirodata-nm": {
      "command": "uvx",
      "args": ["--from", "/absolute/path/to/envirodata-mcp", "envirodata-mcp"],
      "env": {
        "ENVIRODATA_LOG_LEVEL": "INFO"
      }
    }
  }
}
```

With Claude Code: `claude mcp add envirodata-nm -- uvx --from /absolute/path/to/envirodata-mcp envirodata-mcp`.

On start the server writes one block to stderr listing each tool tier, whether it is on and where its flag
came from. Logs go to stderr only (stdout carries the protocol).

## Environment variables

Every flag is read **only from the process environment** (the client's `env` block). Nothing is read from a
`./.env` file in the working directory.

| Variable | Default | Meaning |
|---|---|---|
| `ENVIRODATA_RATE_LIMIT_RPS` | `1.0` | Request rate; can only be lowered. |
| `ENVIRODATA_TIMEOUT_S` | `30` | Read timeout (minimum 30). |
| `ENVIRODATA_MAX_REQUESTS_PER_CALL` | `60` | Request budget per tool call (ceiling 120). |
| `ENVIRODATA_MAX_RESULT_CHARS` | `20000` | Size budget for each result (5,000–60,000), counting the structured content and its text copy together (each copy gets half). |
| `ENVIRODATA_MAX_QUERY_AOI_KM2` | `25000` | Largest AOI accepted by query tools. |
| `ENVIRODATA_CACHE_DIR` | `~/.cache/envirodata-mcp` | Holds the shared throttle timestamp (and the catalog, if enabled). |
| `ENVIRODATA_CATALOG_DISK_CACHE` | `0` | `1` persists layer **metadata** to the cache dir (mode 0600). Off by default. |
| `ENVIRODATA_ENABLE_HIDDEN_TABLES` | `0` | `1` exposes 9 OGC tables the web map hides. No tool argument can do this. |
| `ENVIRODATA_LOG_LEVEL` | `INFO` | Our own loggers only; httpx/httpcore are always WARNING. |
| `ENVIRODATA_ENV_FILE` | unset | Absolute path to a credentials file (see `.env.example`); mode 0600, owned by you. Only `ENVIRODATA_USERNAME`/`ENVIRODATA_PASSWORD` are read. Credentials are not used before M2. |
| `ENVIRODATA_TESTING` / `ENVIRODATA_BASE_URL` | `0` / unset | Testing mode: point the client at another **https** origin. Credentials are never loaded in testing mode. |

Reserved for later milestones: `ENVIRODATA_ENABLE_WRITES`, `ENVIRODATA_ENABLE_PROJECT_WRITES`,
`ENVIRODATA_ALLOW_*`, `ENVIRODATA_DOWNLOAD_DIR`, `ENVIRODATA_FILES_DIR`, `ENVIRODATA_MAX_DOWNLOAD_MB`,
`ENVIRODATA_MAX_REPORT_AOI_KM2`, `ENVIRODATA_AUDIT_LOG`. When write tools arrive, keep them on
"ask every time" in your client; never auto-allow them.

## Tools (M1a)

All tools are read-only (`readOnlyHint`, `openWorldHint`) and return structured output. Coordinates are
always **lon,lat**.

| Tool | Purpose |
|---|---|
| `search_layers` | Search the layer catalog by text, category, group, geometry or downloadability. |
| `get_layer_info` | One layer's description, sources, fields and aliases, feature count, UI legend, download status. |
| `query_features` | Filtered, paged attribute rows of one layer, optionally inside an AOI. `limit=0` = count only. |
| `get_field_values` | Distinct values of one field (optionally inside an AOI). |
| `identify_point` | What contains or touches a point, across up to 35 layers. |
| `summarize_area` | Screening: counts and a few rows per layer (≤ 20) inside an AOI, with progress. |
| `geocode_place` | Place name to coordinates (GNIS), or local parsing of DD/DDM/DMS text. |
| `download_layer` | Official whole-layer download **link** (save mode arrives in M1b). |
| `get_saved_map` | Resolve a saved-map share link or UUID. |

AOIs: `bbox`, `point` (+`buffer_ft`, default 1000), `line` (+`buffer_ft`) and `geojson`
(Polygon/MultiPolygon/Feature/FeatureCollection; points and lines need `buffer_ft`). In M1a an AOI must merge
into a single polygon; holes are dropped (superset, with a warning) and very detailed AOIs are simplified and
expanded outward to fit the site's URL limit.

Resources: `envirodata://catalog/layers`, `envirodata://catalog/groups`, `envirodata://layer/{id_or_name}`,
`envirodata://site/terms`, `envirodata://site/about`, `envirodata://guide/querying`.

## Tests

- `uv run pytest -q` runs the unit tests. They are fully mocked with `respx`; a guard fixture blocks any
  real network access. Committed fixtures under `tests/fixtures/synthetic/` are hand-written and labelled
  `"synthetic": true`; they contain no site content.
- `ENVIRODATA_LIVE=1 uv run pytest -m live tests/live` runs the opt-in live smoke test (about 12 public
  requests at 1 req/s). Run it only with the site operators' tolerance in mind.

## Catalog script

`python3 -I scripts/build_catalog.py -o docs/catalog/layers.json` rebuilds the metadata catalog (9 public
GETs at 1 req/s) with the same builder the server uses.

## Contact

Questions about the data: NHNM, <nhnm@unm.edu>, or the original data owner named in each layer's description.
