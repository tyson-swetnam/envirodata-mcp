# Environment variables

Every setting is read **only from the process environment**, which is your MCP client's `env` block.
Nothing is read from a `./.env` file in the working directory. The only file the server reads settings
from is the credentials file named by `ENVIRODATA_ENV_FILE`, and only the two credential keys are read
from it.

The stderr startup block shows each flag's value and where it came from (`process env` or `default`).
`whoami` reports the same through `flag_sources`.

## Network and budgets

| Variable | Default | Meaning |
|---|---|---|
| `ENVIRODATA_RATE_LIMIT_RPS` | `1.0` | Request rate to the site, shared by all local server processes. Can only be **lowered** |
| `ENVIRODATA_TIMEOUT_S` | `30` | Read timeout in seconds (minimum 30) |
| `ENVIRODATA_MAX_REQUESTS_PER_CALL` | `60` | Request budget per tool call (ceiling 120) |
| `ENVIRODATA_MAX_RESULT_CHARS` | `20000` | Size budget for each result (5,000–60,000), counting the structured content and its text copy together (each copy gets half) |
| `ENVIRODATA_MAX_QUERY_AOI_KM2` | `25000` | Largest AOI accepted by the query tools |

## Files

| Variable | Default | Meaning |
|---|---|---|
| `ENVIRODATA_FILES_DIR` | unset | The only folder [file AOIs](../guide/areas-of-interest.md#file) are read from (symlinks resolved; nothing outside it). Unset turns file AOIs off. Files are at most 25 MB; archives at most 1,000 entries and 200 MB uncompressed, read in place, never extracted. Formats other than GeoJSON need the `[files]` extra |
| `ENVIRODATA_DOWNLOAD_DIR` | `~/EnviroData-NM/downloads` | The only folder files are written to (`download_layer` save mode, `download_project_file`, report PDFs). Created with mode 0700 on the first save. Its real path is resolved when the server starts; if it later resolves elsewhere, saving is refused |
| `ENVIRODATA_MAX_DOWNLOAD_MB` | `100` | Default and upper bound for `max_mb` (hard ceiling 1,024) |
| `ENVIRODATA_CACHE_DIR` | `~/.cache/envirodata-mcp` | Holds the shared throttle timestamp, the shared save quota (timestamps only) and, if enabled, the catalog |
| `ENVIRODATA_CATALOG_DISK_CACHE` | `0` | `1` persists layer **metadata** to the cache folder (mode 0600). Off by default |

## Catalog and logging

| Variable | Default | Meaning |
|---|---|---|
| `ENVIRODATA_ENABLE_HIDDEN_TABLES` | `0` | `1` exposes nine OGC tables that the web map hides. No tool argument can do this |
| `ENVIRODATA_LOG_LEVEL` | `INFO` | Level for the server's own loggers. `httpx` and `httpcore` always stay at WARNING, so request lines with AOI coordinates and filter values are never logged |

## Account

| Variable | Default | Meaning |
|---|---|---|
| `ENVIRODATA_ENV_FILE` | unset | Absolute path to a credentials file (see `.env.example`). It must be a regular file, mode 0600, owned by you. Only `ENVIRODATA_USERNAME` and `ENVIRODATA_PASSWORD` are read from it. Turns on the [account tools](../guide/account.md) |
| `ENVIRODATA_USERNAME`, `ENVIRODATA_PASSWORD` | unset | The credentials, if you set them in the process environment instead of a file |

## Write tools

| Variable | Default | Meaning |
|---|---|---|
| `ENVIRODATA_ENABLE_WRITES` | `0` | `1` registers the tier-A [write tools](../guide/write-tools.md). Needs an account, with testing mode off |
| `ENVIRODATA_ALLOW_DELETE_ANY_SAVED_MAP` | `0` | `1` lets `delete_saved_map` delete any of your saved maps, not only those created by this server process |
| `ENVIRODATA_MAX_REPORT_AOI_KM2` | `1000` | Largest AOI accepted by `generate_report` |
| `ENVIRODATA_AUDIT_LOG` | unset | Absolute path of an optional append-only JSONL [audit log](../guide/write-tools.md#audit-log) of write calls |

## Testing

| Variable | Default | Meaning |
|---|---|---|
| `ENVIRODATA_TESTING` | `0` | `1` turns on testing mode. Credentials are never loaded and the account and write tools are not registered |
| `ENVIRODATA_BASE_URL` | unset | In testing mode only: point the client at another **https** origin |
| `ENVIRODATA_LIVE`, `ENVIRODATA_LIVE_AUTH`, `ENVIRODATA_LIVE_WRITES` | unset | Opt-in switches for the live test suites; see [Development](../about/development.md#live-tests) |

## Reserved

`ENVIRODATA_ENABLE_PROJECT_WRITES` and `ENVIRODATA_ALLOW_UNELICITED_PROJECT_WRITES` are reserved for tier-B
project writes (creating projects, revising their AOI, attaching reports). They are not shipped in this
version, and setting them registers nothing.

## Invalid values

An invalid value is reported on stderr as `ERROR:` or `warning:` in the startup block. Where it is safe,
the server falls back to the default; values that would loosen a safety limit are clamped (for example a
rate above 1 request/second, or a request budget above 120). A configuration error that prevents a safe
start exits with status 2 and the message `envirodata-mcp: configuration error: …`.
