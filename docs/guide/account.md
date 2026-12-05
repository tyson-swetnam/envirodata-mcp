# Account tools

With an EnviroData-NM account configured, five more tools are registered. They are **read-only toward the
site**: they log in, send only GET requests, and log out when the server shuts down. Nothing is created,
changed or deleted on the site by these tools. To make changes, see the opt-in
[write tools](write-tools.md).

## Set up credentials

No tool accepts credentials, and there is no login tool. Credentials come from a private dotenv file that
you name by absolute path.

1. Copy the example file to somewhere **outside any repository**:

    ```bash
    mkdir -p ~/.config/envirodata-mcp
    cp .env.example ~/.config/envirodata-mcp/credentials.env
    chmod 600 ~/.config/envirodata-mcp/credentials.env
    ```

2. Fill in the two keys:

    ```dotenv title="~/.config/envirodata-mcp/credentials.env"
    ENVIRODATA_USERNAME=your-username
    ENVIRODATA_PASSWORD=your-password
    ```

3. Point the server at it in your client's `env` block:

    ```json
    "env": { "ENVIRODATA_ENV_FILE": "/home/me/.config/envirodata-mcp/credentials.env" }
    ```

4. Restart the client and ask the agent to call `whoami` with `check: true`.

The file is refused, and the account tools stay off with an error on stderr, if it is group- or
world-readable, not a regular file, or not owned by you. Only `ENVIRODATA_USERNAME` and
`ENVIRODATA_PASSWORD` are read from it. Every other setting must be in the client's `env` block. You can
also set the two variables directly in the process environment.

!!! note "Testing mode"

    With `ENVIRODATA_TESTING=1`, credentials are never loaded and the account tools are not registered.

## The tools

| Tool | What it does |
|---|---|
| `whoami` | Always registered. Whether an account is configured and logged in, its `user_id` and `roles`, which tiers are on, and where each flag came from. With `check: true` it probes the session live. Never returns the username or email |
| `list_projects` | Your projects, with live progress for any still processing (`include_status`). Projects shared with you may be missing |
| `get_project` | One project: status, `can_edit`, the AOI as a summary or simplified GeoJSON (`aoi`: `none`, `summary`, `geojson`), revisions (`include_revisions`), and files by file id. Never returns download URLs |
| `download_project_file` | Save one project file (PDF report, Shapefile zip, KMZ, attached CSV or document) into `ENVIRODATA_DOWNLOAD_DIR`, with a provenance sidecar |
| `list_report_templates` | Report templates you can run (`scope: "usable"`, shared ones included) or only your own (`scope: "own"`) |
| `list_saved_maps` | Your saved map views, with share links built locally |

### Project AOIs

With an account, the query tools (`query_features`, `get_field_values`, `summarize_area`, `render_map`)
also accept a project AOI:

```json
{ "type": "project", "project_id": 1234 }
```

It uses the AOI of the project's latest revision, read with your account (one extra request). The layer
queries themselves stay anonymous.

### Downloading project files

`download_project_file` takes `project_id`, `file_id` (from `get_project`) and an optional `max_mb`. It
follows the same rules as `download_layer` save mode: no overwriting, a `max_mb` cap, a provenance
sidecar (ids, checksum, terms, no user identity), and the shared quota of 10 saves per hour.

- PDF, zip and KMZ content is checked by its magic bytes, and CSV must be text. Uploaded documents are
  saved with a warning that their content was not verified.
- The site's link is used only if it stays on EnviroData-NM under `/projects/<project_id>/`. Redirects are
  not followed. Any other link gives `unsafe_url`, and nothing is downloaded.

## Privacy

- **Identity separation.** Public tools always use an anonymous connection, even when an account is
  configured. The account uses a separate client and cookie jar.
- **PII scrubbing.** In account results, other people appear only as `[user-N]` placeholders and you as
  `you`. Email addresses are redacted.
- **Untrusted text.** Project titles and descriptions, and file, template and map names, are returned
  under `untrusted_text`.
- **Never exposed.** The username, email, password and session cookie are never logged or returned.

## Login behaviour

- The server logs in lazily, on the first account call (`POST /auth/login`), and logs out on shutdown.
- A failed login gives `auth_failed` without detail.
- Logins are spaced at least **60 seconds** apart. After **3 credential failures**, or 5 login attempts in
  a row without a success (for example while the site is down), the account tools stay off until the
  server restarts. This keeps the account from being locked out. `whoami` reports
  `account_disabled: true`.
- An expired session is renewed automatically. The login, any re-login and the session check count toward
  the calling tool's request budget, and appear in `meta.requests`.

## Known limitations

The project response shapes were inferred from the site's JavaScript, because the test account has no
projects. The saved-map and own-template shapes have been observed live. List items that can't be read
are skipped and counted in `skipped_items`, with a warning, so one bad item doesn't fail the whole call.
