# Architecture

`envirodata-mcp` is a Python package (`src/envirodata_mcp`) built on the MCP Python SDK 2.x
(`MCPServer`). It runs as a stdio server started by your MCP client.

## Request path

```mermaid
flowchart TB
    subgraph Client["MCP client"]
        A[Agent]
    end
    subgraph Server["envirodata-mcp (one process per client)"]
        T[Tool layer<br/>tools/*] --> W[run_tool wrapper<br/>budget, envelope, size cap]
        T --> G[geo/*<br/>AOI preparation]
        T --> CAT[catalog/*<br/>metadata in memory]
        T --> SAFE[safety/*<br/>sanitize, PII, confirm, files, quotas]
        T --> HTTP[client/http<br/>EnviroDataClient]
        T --> SESS[client/session<br/>SessionManager]
        SESS --> HTTP2[separate client + cookie jar]
        HTTP --> AL[allowlist + deny-list]
        HTTP2 --> AL
        AL --> TH[cross-process throttle]
        TH --> ERR[error normalizer]
    end
    A <-- stdio --> T
    ERR <-- HTTPS --> SITE[(envirodata-nm.unm.edu)]
```

Every tool call follows the same steps:

1. **Validate** the arguments against the pydantic schema. Failures become structured `invalid_input` or
   `invalid_filter` errors that don't echo the rejected values.
2. **Prepare** the inputs: resolve layer references against the catalog, prepare the AOI (buffer, drop
   holes, simplify, encode).
3. **Estimate** the requests needed and check them against the per-call budget, before any I/O.
4. **Request** through `EnviroDataClient`, which is the only component that talks to the site: allowlist
   check, throttle, no redirects, safe-only retries, error normalization.
5. **Shape** the result: sanitize server strings, scrub PII (account tools), add the caveat, provenance
   and `meta`, and cut it to fit the result size budget.

## Packages

| Package / module | Responsibility |
|---|---|
| `server.py` | Assembles the MCP server: tool registration per tier, descriptions, annotations, resources, server instructions |
| `__main__.py` | Entry point: load configuration, configure logging, print the startup block, serve over stdio |
| `config.py` | Settings from the process environment and the credentials file; tier logic; startup report |
| `models.py` | Pydantic input and output models (layer references, filters, result envelopes) |
| `resources.py` | The six MCP resources |
| `render.py` | WMS GetMap compositing with Pillow for `render_map` |
| **`client/`** | |
| `http.py` | `EnviroDataClient`: the only component that sends requests. Connection pool, `follow_redirects=False`, URL checks |
| `allowlist.py` | The (method, path template) allowlist with path normalization, and the PII deny-list |
| `throttle.py` | Cross-process throttle using a shared timestamp file |
| `budget.py` | Per-call request budget: estimate first, hard counter during the call |
| `retry.py` | Retries for safe requests only |
| `errors.py` | The error taxonomy, fixed hints and the response normalizer |
| `session.py` | `SessionManager`: lazy login, re-login, logout, lockout protection, write sending |
| **`catalog/`** | |
| `builder.py`, `store.py` | Build the metadata catalog from the site's public endpoints; keep it in memory (optionally on disk) |
| `fields.py` | Per-layer field metadata and alias mapping |
| `search.py` | Local ranking for `search_layers` |
| `legend.py` | The web map's legend as text |
| **`geo/`** | |
| `aoi.py` | AOI models and preparation (parts, holes, hull vs. per-part) |
| `buffer.py` | Buffers in feet, in a local azimuthal-equidistant projection |
| `encode.py` | AOI encoding for the site's attribute endpoint, within its URL limit |
| `files.py` | File AOIs (GeoJSON natively; other formats through pyogrio) |
| `features.py` | Feature geometry fetching for `query_features` |
| `axis.py`, `coords.py` | Axis-order checks; DD/DDM/DMS parsing |
| **`safety/`** | |
| `sanitize.py` | The single sanitizer that every server string passes through |
| `pii.py` | The PII scrubber for account results |
| `provenance.py` | The result envelope: caveat, absence note, provenance, `meta` |
| `disclaimer.py` | Fixed safety texts and server instructions |
| `budget.py` | The result size budget, enforced after serialization |
| `confirm.py` | Two-phase confirmation: previews, HMAC tokens, elicitation |
| `files.py` | No-overwrite writing, download folder checks, provenance sidecars |
| `quotas.py` | The cross-process save quota |
| `audit.py` | The optional append-only audit log |
| **`tools/`** | |
| `public.py`, `download.py`, `geometry.py`, `parts.py`, `render_map.py` | Public tools |
| `whoami.py`, `account.py`, `project_files.py` | Status and account tools |
| `writes.py`, `reports.py`, `write_runner.py`, `write_tables.py` | Write tools and their shared runner |
| `common.py` | App state, the `run_tool` wrapper, error and success results |

## Design choices

- **Live proxy, no mirroring.** Required by the EnviroData-NM Terms. Only metadata is cached.
- **One component talks to the network.** Every request passes the same allowlist, throttle, budget and
  error normalizer, including logins and writes.
- **Tiers decide registration.** Tools that aren't enabled are not registered at all, rather than
  registered and refusing. With writes off, the tool list is exactly the same as in M2; a unit test
  checks this.
- **Fixed texts.** Descriptions, hints, previews and safety texts are written in code, never built from
  server strings. A unit test pins every tool description against the design document.
- **Fail closed.** Unclear answers to writes give `outcome_unknown`, never a guess.

The full design document (`docs/mcp-design.md`) and the site evaluations are kept in the repository.
