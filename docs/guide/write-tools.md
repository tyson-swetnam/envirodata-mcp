# Write tools (opt-in)

With `ENVIRODATA_ENABLE_WRITES=1` in the client's `env` block **and** an account configured (testing mode
off), five more tools are registered. Without the flag they are not listed at all, and every other tool
keeps exactly the same description and schema.

!!! danger "Keep write tools on 'ask every time'"

    In your client's permission settings, never auto-allow these tools. The confirmation step protects
    against mistakes, not against a client that approves on its own.

## Enable

```json
"env": {
  "ENVIRODATA_ENV_FILE": "/home/me/.config/envirodata-mcp/credentials.env",
  "ENVIRODATA_ENABLE_WRITES": "1"
}
```

The stderr startup block then says `tier writes: on: tier-A write tools registered`, or
`off: needs an account` when the flag is set without one. A `write options` line says whether
delete-any-saved-map and the audit log are on (it never shows the log's path). `whoami` lists the tiers.

## The tools

| Tool | What it does | Undo |
|---|---|---|
| `save_map_view` | Saves a map view (visible layers, center or bbox, zoom, basemap) to your account. Returns its `id`, `uuid` and a `share_url` | `delete_saved_map` |
| `delete_saved_map` | Permanently deletes a saved map. Its share link stops working for everyone | None |
| `update_project_metadata` | **Experimental.** Changes the title and/or description of a project you can edit. The area and outputs never change | Edit again; the preview shows the current values |
| `generate_report` | **Experimental.** Starts a PDF report job, from a template or as a quick report over 1–20 layers, and saves the PDF | None: a report job can't be deleted |
| `get_report_job` | Follows a job started by `generate_report` in this server process and saves its PDF when done. Read-only on the site | n/a |

### `save_map_view`

```json
{
  "name": "Middle Rio Grande wetlands",
  "layers": [{ "layer": "NWI Polygons" }, { "layer": "Streams", "opacity": 0.8 }],
  "bbox": [-106.80, 34.90, -106.55, 35.20],
  "basemap": "topo"
}
```

- `layers`: 1–30 visible layers, each with an optional `opacity` (0–1). Every other web-map layer is saved
  hidden.
- Give either `center` (`[lon, lat]`) or `bbox`. `zoom` (5–16) defaults to the zoom that fits the bbox, or
  12 with a center.
- `basemap`: `topo` (default), `satellite`, `terrain`, `streets`, `lightgray`, `natgeo` or `osm`.

!!! warning "Share links are public"

    Anyone with a saved map's share link can open it.

### `delete_saved_map`

Give `map_id` or `uuid` (a UUID or share link). By default, only maps saved by `save_map_view` in **this
server process** can be deleted. Set `ENVIRODATA_ALLOW_DELETE_ANY_SAVED_MAP=1` to allow any of your saved
maps; the preview then shows the map's id, name and creation date.

### `update_project_metadata`

Give `project_id` and `title` (1–255 characters) and/or `description` (up to 2,000 characters; an empty
string clears it). You need edit rights on the project, or you get `forbidden`.

### `generate_report` and `get_report_job`

```json
{
  "aoi": { "type": "point", "lon": -106.6504, "lat": 35.0844, "buffer_ft": 1320 },
  "template_id": 12,
  "wait_s": 300,
  "download": true
}
```

- Give `template_id` (from `list_report_templates` with `scope: "usable"`) **or** `layers` (1–20, for a
  quick report).
- The AOI can be at most `ENVIRODATA_MAX_REPORT_AOI_KM2` (1,000 km² by default).
- The tool waits up to `wait_s` (0–900, default 300) with progress updates, and saves the PDF into
  `ENVIRODATA_DOWNLOAD_DIR` with a provenance sidecar. If the job is still running, it returns its
  `job_id`; follow it with `get_report_job` (`wait_s` 0–600).
- Once the job exists, a failure to follow it or to save its PDF is reported next to the job
  (`poll_error`, `download_error`), not as an error. That way the job is followed rather than started
  again.
- `get_report_job` accepts only job ids returned by `generate_report` in this server process. The job list
  is kept in memory, so a restart forgets it.

### What "experimental" means

The request and response shapes of `update_project_metadata` and `generate_report` follow the site's page
code but have not yet been observed on the live site: the report-job capture has not been run, and the
test account has no project. These tools say so in their descriptions, in `meta.warnings` and with
`experimental: true` in their results. They fail closed on any answer they can't read: `outcome_unknown`
once the change may have happened, `upstream_error` otherwise. They never guess. The saved-map shapes were
observed live on 2026-12-03.

## Two-phase confirmation

Every tool that changes the site works in two steps.

```mermaid
sequenceDiagram
    actor User
    participant Agent
    participant Server as envirodata-mcp
    participant Site as EnviroData-NM
    Agent->>Server: save_map_view(args)
    Server-->>Agent: preview + confirmation_token (nothing changed)
    Agent->>User: show preview, ask for approval
    User->>Agent: "yes"
    Agent->>Server: save_map_view(args, confirm=true, token)
    opt client supports elicitation
        Server->>User: yes/no prompt with the preview
        User-->>Server: accept
    end
    Server->>Site: POST (sent at most once)
    Site-->>Server: result
    Server-->>Agent: id, uuid, share_url
```

1. **Preview.** Call the tool without `confirm`. Nothing is changed. The result has a `preview` and a
   `confirmation_token` that expires at `expires_at`.
2. **Confirm.** Show the preview to the user. Only after they explicitly approve, call the tool again with
   the **same arguments**, `confirm: true` and the token.

The preview is a fixed-format text block (`preview.text`), plus structured fields (`action`, `reversible`,
`endpoint`, `side_effects`, `values`, `warnings`). Any user or site text appears only in quotes, sanitized
and capped at 80 characters. For example (values are illustrative; the layout is the server's):

```text
Action:     Save a map view to your EnviroData-NM account and create a share link
Reversible: yes (delete_saved_map, for maps created by this server process)
Endpoint:   POST /projects/api/saved-maps
Effects:    anyone with the share link can open it (share links are public)
            the view stores all 140 web-map layers; 2 visible
Name:       "Middle Rio Grande wetlands"
Visible layers:292, 282
Center:     -106.675000, 35.050000
Zoom:       11
Basemap:    topo
```

### Tokens

- **Single use**, valid for **10 minutes**.
- Bound (HMAC-SHA256, with a per-process key) to the tool, its arguments and the exact request that will
  be sent. If anything changes in between, the token is refused with `confirmation_invalid` and a new
  preview is needed.
- Arguments that don't affect the change, such as `wait_s` and `download` on `generate_report`, are not
  part of the binding.

### Elicitation

When the MCP client declares elicitation support (form mode), the server also asks the user directly,
with a yes/no prompt that shows the preview, before making the change. Depending on the protocol version,
this is a mid-call request or (on protocol 2026-07-28 and later) an input request that the client answers
by retrying the call.

| Outcome | Result |
|---|---|
| User accepts | The change is made |
| User declines or dismisses | `confirmation_required`; the token is used up |
| The prompt fails in transit | `confirmation_unavailable`; the token stays valid |
| The client declares elicitation but the connection can't carry it | `confirmation_unavailable`. The server never skips a prompt the client said it can show |

Clients that don't declare elicitation rely on the token and on the agent asking for approval.

## No automatic retries

A state-changing request is sent **at most once**. The only exception: if the site answers the write
itself with a redirect to its login page, the server logs in again and sends it once more; nothing was
changed in that case.

A timeout or an unclear answer gives `outcome_unknown`, with a fixed hint that says what to check (for
example `list_saved_maps`) before trying again with a new preview and approval. If no connection could be
made, the error says that nothing was sent.

## Quotas

| Limit | Value |
|---|---|
| Report jobs running at once | 1 per server process |
| Report jobs started | 5 per hour per server process |
| Saved files (report PDFs, `download_layer` save, `download_project_file`) | 10 per hour, shared by all local server processes |

Write calls also count toward the per-call request budget.

## Audit log

Set `ENVIRODATA_AUDIT_LOG=/absolute/path/audit.jsonl` to append one JSON line for every write request that
was sent (or may have been sent):

- time, tool, endpoint template (never a filled-in path), the resulting ids (map id and uuid, job id,
  project id) and the outcome
- **never** geometry, data rows, names, titles, descriptions, previews, usernames, emails, cookies or
  credentials

The file is created with mode 0600 and never truncated.

## Not shipped

Tier-B project writes (`create_project`, `revise_project_aoi`, `attach_report_to_project`) are not part of
this version, whatever the flags say. `ENVIRODATA_ENABLE_PROJECT_WRITES` and
`ENVIRODATA_ALLOW_UNELICITED_PROJECT_WRITES` are reserved and register nothing.
