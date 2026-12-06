# envirodata-mcp

A single-user [MCP](https://modelcontextprotocol.io) server (stdio) that lets an LLM agent find, query and
screen the New Mexico environmental map layers of
[EnviroData-NM](https://envirodata-nm.unm.edu) (Natural Heritage New Mexico, UNM).

- **Live, per-user proxy.** Every data result comes from a live request made for that tool call. No rows,
  features, images or files are cached or mirrored; only layer metadata is held in memory.
- **Polite client.** About 1 request per second, shared by every local server process, a request budget per
  tool call, retries only for safe requests, and a descriptive User-Agent.
- **Read-only on the site by default.** This version covers milestones **M1a, M1b, M2 and M3**: the 10 public tools
  listed below (M1a's nine core tools plus `render_map`, with geometry output, multi-part and file AOIs and save-mode
  downloads added in M1b), `whoami`, and, with an EnviroData-NM account configured, five read-only account tools
  (M2). No account is needed for the public tools. Nothing is written to the site unless you opt in to the
  [write tools](#write-tools-opt-in) (M3) with `ENVIRODATA_ENABLE_WRITES=1`; with the flag off the same tools
  are registered as in M2. The only local writes are `download_layer(mode="save")`, `download_project_file` and report
  PDFs, which write into `ENVIRODATA_DOWNLOAD_DIR`, and only when explicitly asked.

**Documentation:** <https://tyson-swetnam.github.io/envirodata-mcp/> (sources in [`docs/`](docs/), built with
MkDocs; see [Development](docs/about/development.md#documentation) to preview it locally).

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

**Distribution.** The source code is public under the [BSD 3-Clause license](LICENSE); it contains no
EnviroData-NM data (site content such as `docs/catalog/layers.json` is git-ignored). The package is not published
to PyPI: each user installs it from this repository and runs their own copy. A shared or hosted deployment waits
for NHNM's answer on whether that is acceptable under the Terms (design §13.2).

## Install

Requires Python ≥ 3.11 and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/tyson-swetnam/envirodata-mcp.git
cd envirodata-mcp
uv venv && uv pip install -e '.[dev]'
uv run pytest -q          # unit tests (no network)
uv run ruff check
```

Optional extra `[files]`: `file` AOIs in `.geojson`/`.json` work without it, but zipped shapefiles (`.zip`),
`.gpkg`, `.kml` and `.kmz` need [pyogrio](https://pyogrio.readthedocs.io):

```bash
uv pip install -e '.[files]'
```

Without the extra, such a file gives an `invalid_input` error that names the extra.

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
| `ENVIRODATA_FILES_DIR` | unset | The only folder `file` AOIs are read from (symlinks resolved; nothing outside it). Unset turns file AOIs off. Files are at most 25 MB; archives at most 1,000 entries and 200 MB uncompressed, read in place, never extracted. Formats other than GeoJSON need the `[files]` extra. |
| `ENVIRODATA_DOWNLOAD_DIR` | `~/EnviroData-NM/downloads` | The only folder files are written to (`download_layer` with `mode="save"`, and `download_project_file`; both share the save quota). Created with mode 0700 on the first save. Its real path is resolved when the server starts; if it later resolves elsewhere (for example a re-pointed symlink), saving is refused. |
| `ENVIRODATA_MAX_DOWNLOAD_MB` | `100` | Default and upper bound for `max_mb` (hard ceiling 1024). |
| `ENVIRODATA_CACHE_DIR` | `~/.cache/envirodata-mcp` | Holds the shared throttle timestamp and the shared save quota (timestamps only), and the catalog, if enabled. |
| `ENVIRODATA_CATALOG_DISK_CACHE` | `0` | `1` persists layer **metadata** to the cache dir (mode 0600). Off by default. |
| `ENVIRODATA_ENABLE_HIDDEN_TABLES` | `0` | `1` exposes 9 OGC tables the web map hides. No tool argument can do this. |
| `ENVIRODATA_LOG_LEVEL` | `INFO` | Our own loggers only; httpx/httpcore are always WARNING. |
| `ENVIRODATA_ENV_FILE` | unset | Absolute path to a credentials file (see `.env.example`); mode 0600, owned by you. Only `ENVIRODATA_USERNAME`/`ENVIRODATA_PASSWORD` are read. Turns on the account tools (see [Account tools](#account-tools-m2)). |
| `ENVIRODATA_TESTING` / `ENVIRODATA_BASE_URL` | `0` / unset | Testing mode: point the client at another **https** origin. Credentials are never loaded in testing mode. |
| `ENVIRODATA_ENABLE_WRITES` | `0` | `1` registers the tier-A [write tools](#write-tools-opt-in) (needs an account; testing mode off). |
| `ENVIRODATA_ALLOW_DELETE_ANY_SAVED_MAP` | `0` | `1` lets `delete_saved_map` delete any of your saved maps, not only those created by this server process. |
| `ENVIRODATA_MAX_REPORT_AOI_KM2` | `1000` | Largest AOI accepted by `generate_report`. |
| `ENVIRODATA_AUDIT_LOG` | unset | Absolute path of an optional append-only JSONL audit log of write calls (see [Write tools](#write-tools-opt-in)). |

Reserved, not shipped in this version: `ENVIRODATA_ENABLE_PROJECT_WRITES` and
`ENVIRODATA_ALLOW_UNELICITED_PROJECT_WRITES` (tier B: creating projects, revising their AOI, attaching reports).
Setting them registers nothing.

## Tools

Unless the [write tools](#write-tools-opt-in) are enabled, all tools are read-only on the site (`openWorldHint`)
and return structured output; the only local writes are `download_layer` with `mode="save"` and
`download_project_file`, into `ENVIRODATA_DOWNLOAD_DIR` (these two are not marked `readOnlyHint`, so clients that
honour annotations ask first). Coordinates are always **lon,lat**.

| Tool | Purpose |
|---|---|
| `search_layers` | Search the layer catalog by text, category, group, geometry or downloadability. |
| `get_layer_info` | One layer's description, sources, fields and aliases, feature count, UI legend, download status. |
| `query_features` | Filtered, paged attribute rows of one layer, optionally inside an AOI. `limit=0` = count only. `geometry="summary"` adds bbox, area and vertex count per row; `geometry="full"` returns a simplified GeoJSON FeatureCollection (≤ 5,000 vertices per page, fewer when the result size budget is small: about 290 at the default 20,000 characters). |
| `get_field_values` | Distinct values of one field (optionally inside an AOI). |
| `identify_point` | What contains or touches a point, across up to 35 layers. |
| `summarize_area` | Screening: counts and a few rows per layer (≤ 20) inside an AOI, with progress. |
| `geocode_place` | Place name to coordinates (GNIS), or local parsing of DD/DDM/DMS text. |
| `download_layer` | Official whole-layer download **link**; with `mode="save"`, streams the file into `ENVIRODATA_DOWNLOAD_DIR` (never overwrites, verifies type and magic bytes, SHA-256, `<file>.provenance.json` sidecar; `max_mb` cap; 10 saves per hour shared by all local server processes, every attempt counts). |
| `get_saved_map` | Resolve a saved-map share link or UUID. |
| `render_map` | PNG overview of 1–5 layers over an AOI, returned as image content, with optional server legend images. No basemap; layers drawn in the order given (first at the bottom) on white, AOI outline on top. Extent up to 1,000,000 km² (statewide works). |

AOIs: `bbox`, `point` (+`buffer_ft`, default 1000), `line` (+`buffer_ft`), `geojson`
(Polygon/MultiPolygon/Feature/FeatureCollection; points and lines need `buffer_ft`) and `file` (a file inside
`ENVIRODATA_FILES_DIR`, at most 25 MB: `.geojson`/`.json`; `.zip` shapefiles, `.gpkg`, `.kml` and `.kmz` need the
optional `[files]` extra, `uv pip install -e '.[files]'`), plus `project` with an account (see
[Account tools](#account-tools-m2)). Holes are dropped (superset, with a warning) and very
detailed AOIs are simplified and expanded outward to fit the site's URL limit. An AOI of up to 10 separate parts is
queried as the parts' convex hull when they lie close together, otherwise part by part: `query_features` then pages
with `cursor`/`next_cursor` and reports `total_count_by_part` and `count_exactness`.

**`render_map` caveat.** Map images use the site's **default server styles, not the web map's colours**, and the
text legend from `get_layer_info` (UI symbology) does not describe them. Some layers, such as counties and
interstate highways, are drawn with 0 opacity by the server and never show; they are listed in
`invisible_layers`. Any other blank layer is listed in `no_visible_features`: the view may be empty or the layer
unstyled, and pixels cannot tell which. The server's own legend images (`include_server_legend`) are cropped to
1,024 px a side, and an invisible layer's legend swatch does not appear in the map.

### Account tools (M2)

With an EnviroData-NM account configured, five more tools are registered. They are **read-only toward the site**:
they log in (`POST /auth/login`, lazily, on the first account call), send only GETs, and log out on shutdown
(`POST /auth/logout`). Nothing is created, changed or deleted on the site by these tools; see
[Write tools](#write-tools-opt-in) for the opt-in tools that do.

| Tool | Purpose |
|---|---|
| `whoami` | Always registered. Whether an account is configured and logged in (`check=true` probes the session live), the account's `user_id` and roles, and which tool tiers are on. Never returns the username or email. |
| `list_projects` | Your projects, with live progress for any still processing. Projects shared with you may be missing. |
| `get_project` | One project: status, `can_edit`, AOI summary or simplified GeoJSON, revisions, and files by file id. Never returns download URLs. |
| `download_project_file` | Save one project file (PDF report, Shapefile zip, KMZ, attached CSV or document) into `ENVIRODATA_DOWNLOAD_DIR`, with a `<file>.provenance.json` sidecar (ids, checksum, terms; no user identity). The site's link is used only if it stays on the site under `/projects/<project_id>/` (an interim rule until the link pattern is known); redirects are not followed. PDF, zip and KMZ content is checked by its magic bytes and CSV must be text; uploaded documents are saved with a warning that their content was not verified. Same no-overwrite rules, `max_mb` cap and 10-saves-per-hour quota (shared with `download_layer`). |
| `list_report_templates` | Report templates you can run (`scope="usable"`) or your own (`scope="own"`). |
| `list_saved_maps` | Your saved map views, with share links built locally. |

With an account, the query tools (`query_features`, `get_field_values`, `summarize_area`, `render_map`) also
accept a project AOI, `{"type": "project", "project_id": N}`: the AOI of the project's latest revision, read
with your account (one extra request); the layer queries themselves stay anonymous. `get_saved_map` retries a
share link once with your account if the site redirects the anonymous request to its login page.

The project shapes are inferred from the site's JavaScript (the test account has no projects); the saved-map and
own-template shapes have been observed. List items that cannot be read are skipped and counted in `skipped_items`,
with a warning, rather than failing the call. Project file links are accepted only under the narrow interim rule described in the design (§3.1, row 21);
a link outside it gives `unsafe_url` and nothing is downloaded.

**Credentials.** No tool accepts credentials and there is no login tool. Put `ENVIRODATA_USERNAME` and
`ENVIRODATA_PASSWORD` in a dotenv file outside any repository, make it private, and name it by **absolute path** in
the client's `env` block:

```bash
chmod 600 /absolute/path/to/envirodata.env
```

```json
"env": { "ENVIRODATA_ENV_FILE": "/absolute/path/to/envirodata.env" }
```

The file is refused (and the account tools stay off, with an error on stderr) if it is group- or world-readable,
not a regular file, or not owned by you. Only the two credential keys are read from it. The two variables may
instead be set in the process environment. There is no `./.env` default. **Testing mode**
(`ENVIRODATA_TESTING=1`) never loads credentials and does not register the account tools.

**Privacy.** Public tools always use an anonymous connection, even when an account is configured. Account results
pass a PII scrubber: other people appear only as `[user-N]` placeholders and you as `you`, email addresses are
redacted, and project titles, descriptions, file, template and map names are returned under `untrusted_text`.
The username, email, password and session cookie are never logged or returned. A failed login gives `auth_failed`
without detail; logins are spaced at least 60 s apart and, after 3 credential failures (or 5 login attempts in a
row without a success, for example while the site is down), the account tools stay off until the server restarts,
so the account cannot be locked out. Logging in, re-logging in after an expired session and the session check
count toward the calling tool's request budget and appear in `meta.requests`.

### Write tools (opt-in)

With `ENVIRODATA_ENABLE_WRITES=1` in the client's `env` block **and** an account configured (testing mode off), five
more tools are registered (M3, tier A). Without the flag they are not listed at all; every other tool keeps the
same description and schema whether the flag is on or off. The stderr startup block says `tier writes: on: tier-A write tools
registered` when they are on (or `off: needs an account` when the flag is set without one), a `write options` line
says whether delete-any-saved-map and the audit log are on (never the log's path), and `whoami` lists the tiers.

| Tool | What it does |
|---|---|
| `save_map_view` | Saves a map view (visible layers, center or bbox, zoom, basemap) to your account and returns its id, uuid and a share link. The view stores the web map's full layer state (unselected layers hidden). **Share links are public**: anyone with the link can open it. |
| `delete_saved_map` | Permanently deletes a saved map; its share link stops working for everyone. By default only maps saved by `save_map_view` in this server process can be deleted; `ENVIRODATA_ALLOW_DELETE_ANY_SAVED_MAP=1` allows any of your saved maps (the preview then shows the map's id, name and creation date). |
| `update_project_metadata` | **Experimental.** Changes the title and/or description of a project you can edit; the preview shows the current and new values, so it can be undone by editing again. The area and outputs are never changed. |
| `generate_report` | **Experimental.** Starts a PDF report job on the site, from a report template (`template_id` from `list_report_templates`) or as a quick report over 1–20 layers, for an AOI of at most `ENVIRODATA_MAX_REPORT_AOI_KM2`. A report job cannot be deleted. It waits up to `wait_s` (default 300 s) with progress updates and saves the PDF into `ENVIRODATA_DOWNLOAD_DIR` with a provenance sidecar; if the job is still running it returns its `job_id`. Once the job exists, a failure to follow it or save its PDF is reported next to the job (`poll_error`, `download_error`), not as an error, so the job is followed rather than started again. |
| `get_report_job` | Follows a job started by `generate_report` in this server process (read-only on the site) and saves its PDF when done. Other job ids are refused; the job list is in memory and a restart forgets it. |

"Experimental" means the request and response shapes have not yet been observed on the live site (they follow the
site's page code): the report-job capture was not run and the test account has no project. These tools say so in
their descriptions, in `meta.warnings` and with `experimental: true` in their results, and they fail closed on an
answer they cannot read (`outcome_unknown` once the change may have happened, otherwise `upstream_error`) rather
than guessing. The saved-map shapes were observed live (2026-12-03).

**Two-phase confirmation.** Every tool that changes the site works in two steps:

1. Call it without `confirm`: nothing is changed. The result is a `preview` (a fixed-format description of the
   action, whether it can be undone, the request, its effects and the values, with any user or site text only in
   quotes) and a `confirmation_token`.
2. Show the preview to the user. Only after they explicitly approve, call the tool again with the same arguments,
   `confirm=true` and the token.

Tokens are single-use, expire after 10 minutes and are bound (HMAC-SHA256, with a per-process key) to the tool, its
arguments and the exact request that will be sent; if anything changed in between, the token is refused with
`confirmation_invalid` and a new preview is needed. **Elicitation:** when the MCP client declares it (form mode), the
server also asks the user directly (a yes/no prompt showing the preview) before the change: as a mid-call request, or,
on protocol 2026-07-28 and later, as an input request that the client answers by retrying the call. Declining or
dismissing it returns `confirmation_required` and uses the token up; a prompt that fails in transit returns
`confirmation_unavailable` and the token stays valid. A client that declares elicitation over a connection that
cannot carry the prompt gets `confirmation_unavailable`; the server does not skip a prompt the client said it can
show. Clients that do not declare elicitation rely on the token and the model asking for approval.

**Keep the write tools on "ask every time"** in your client's permission settings; never auto-allow them. The
confirmation protects against mistakes, not against a client that approves on its own.

**No automatic retries.** A state-changing request is sent at most once (the only exception: if the site answers
the write itself with a redirect to its login page, the server logs in again and sends it once more; nothing was
changed in that case). A timeout or an unclear answer is `outcome_unknown` with a fixed hint saying what to check
(for example `list_saved_maps`) before trying again, with a new preview and approval. If no connection could be made,
the error says that nothing was sent.

**Quotas.** At most 1 report job running and 5 started per hour (per server process). Report PDFs count toward the
10 saves per hour shared with `download_layer` and `download_project_file`. Write calls also count toward the
per-call request budget.

**Audit log.** `ENVIRODATA_AUDIT_LOG=/absolute/path/audit.jsonl` appends one JSON line per write request that was
sent (or may have been): time, tool, endpoint template (never a filled-in path), the resulting ids (map id and
uuid, job id, project id) and the outcome. It never contains geometry, data rows, names, titles, descriptions,
previews, usernames, emails, cookies or credentials. The file is created with mode 0600 and never truncated.

Not shipped: tier-B project writes (`create_project`, `revise_project_aoi`, `attach_report_to_project`) are not
part of this version whatever the flags say.

Resources: `envirodata://catalog/layers`, `envirodata://catalog/groups`, `envirodata://layer/{id_or_name}`,
`envirodata://site/terms`, `envirodata://site/about`, `envirodata://guide/querying`.

## Tests

- `uv run pytest -q` runs the unit tests. They are fully mocked with `respx`; a guard fixture blocks any
  real network access. Committed fixtures under `tests/fixtures/synthetic/` are hand-written and labelled
  `"synthetic": true`; they contain no site content.
- `ENVIRODATA_LIVE=1 uv run pytest -m live tests/live` runs the opt-in live smoke tests. They share one
  server, so the catalog is built once: about 40 public requests in total at 1 req/s. Run them only with
  the site operators' tolerance in mind.
- `ENVIRODATA_LIVE=1 ENVIRODATA_LIVE_AUTH=1 ENVIRODATA_ENV_FILE=/absolute/path/to/envirodata.env uv run pytest -m live
  tests/live/test_live_account.py` runs the M2 account check (about 12 read-only requests and a 61 s pause
  between the two logins): login, re-login, the account tools, logout, and a scan of every tool result and of
  stderr for the username, email addresses and the session cookie.
- `ENVIRODATA_LIVE=1 ENVIRODATA_LIVE_AUTH=1 ENVIRODATA_LIVE_WRITES=1 ENVIRODATA_ENV_FILE=/absolute/path/to/envirodata.env
  uv run pytest -m live tests/live/test_live_writes.py` runs the M3 saved-map round trip **against your account**
  (about 18 requests, 9 of them the public catalog build): it saves a temporary map named
  `mcp-live-test (temporary)` (preview, then confirm), reads it through an anonymous server, finds it in
  `list_saved_maps`, deletes it (preview, then confirm) and checks that it is gone, with the same PII scan. It turns
  the write tier on in its own settings only. If anything fails after the map was saved, it deletes the map in
  cleanup; if even that fails, it says so and you should delete the map on the projects page. No report job, project
  update or template is touched.

## Catalog script

`python3 -I scripts/build_catalog.py -o docs/catalog/layers.json` rebuilds the metadata catalog (9 public
GETs at 1 req/s) with the same builder the server uses.

## Contact

Questions about the data: NHNM, <nhnm@unm.edu>, or the original data owner named in each layer's description.

## License

Copyright (c) 2026, The Regents of the University of New Mexico. Developed by the Center for Advanced Research
Computing (CARC) at The University of New Mexico and individual contributors. Released under the
[BSD 3-Clause license](LICENSE).

The license covers this software only. EnviroData-NM data accessed through it remain subject to the
[EnviroData-NM Terms](https://envirodata-nm.unm.edu/terms) and belong to NHNM and its data partners.
