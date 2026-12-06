# Changelog

## 0.1.0

Version 0.1.0 covers the first four milestones.

### M3: gated tier-A write tools (2026-12-03, merged 2026-12-05)

- Five opt-in write tools, registered only with `ENVIRODATA_ENABLE_WRITES=1` and an account:
  `save_map_view`, `delete_saved_map`, `update_project_metadata` (experimental), `generate_report`
  (experimental) and `get_report_job`.
- Two-phase confirmation with single-use HMAC-bound tokens, and MCP elicitation when the client supports
  it.
- No automatic retries for writes; `outcome_unknown` with a fixed hint on any unclear outcome.
- Report-job quotas (1 running, 5 per hour) and an optional JSONL audit log.
- `ENVIRODATA_ALLOW_DELETE_ANY_SAVED_MAP` and `ENVIRODATA_MAX_REPORT_AOI_KM2`.
- With writes off, the tool list is identical to M2.

### M2: authenticated read-only account tools (2026-12-03)

- The session manager: lazy login, re-login, logout on shutdown, login spacing and lockout protection.
- `whoami` (always registered) and five read-only account tools: `list_projects`, `get_project`,
  `download_project_file`, `list_report_templates`, `list_saved_maps`.
- Project AOIs (`{"type": "project", "project_id": N}`) for the query tools.
- The PII scrubber and `untrusted_text` for user-written names.
- The strict credentials file (`ENVIRODATA_ENV_FILE`).

### M1b: richer AOIs, geometry, maps and saving (2026-12-02)

- Multi-part AOIs (up to 10 parts), queried as a hull or part by part, with cursor paging.
- File AOIs from `ENVIRODATA_FILES_DIR`, with the optional `[files]` extra for shapefiles, GeoPackage,
  KML and KMZ.
- `query_features` geometry output (`summary` and `full`).
- `render_map`.
- `download_layer` save mode, with no-overwrite writing, content checks, provenance sidecars and the
  cross-process save quota. `download_layer` is annotated as not read-only.

### M1a: public read-only core (2026-12-02)

- Nine public tools: `search_layers`, `get_layer_info`, `query_features`, `get_field_values`,
  `identify_point`, `summarize_area`, `geocode_place`, `download_layer` (link mode) and `get_saved_map`.
- The metadata catalog, the request allowlist, the cross-process throttle, per-call budgets, the error
  taxonomy, the sanitizer and the result envelope with caveat, disclaimer and provenance.
- The six MCP resources.

## Planned

- Capture the live report-job flow, so that `generate_report` is no longer experimental.
- Tier-B project writes (`create_project`, `revise_project_aoi`, `attach_report_to_project`), pending
  agreement with NHNM.
