# FAQ and troubleshooting

## General

??? question "Do I need an EnviroData-NM account?"

    No. The ten public tools and `whoami` work without one. An account adds the read-only
    [account tools](../guide/account.md) and, if you opt in, the [write tools](../guide/write-tools.md).

??? question "Does the server store EnviroData-NM data?"

    No. It is a live proxy: every data result comes from a live request for that tool call. Only layer
    metadata is kept in memory, and on disk only if you set `ENVIRODATA_CATALOG_DISK_CACHE=1`. The only
    files it writes are the ones you explicitly ask it to save.

??? question "Can I share the answers?"

    Keep the caveat with any answer you share, and don't redistribute the data itself to outside parties.
    See [Data use and Terms](data-terms.md).

??? question "Can I use the results for a regulatory review?"

    No. EnviroData-NM data are not regulatory, and no records found is not evidence of absence. For
    official project review, use the NMDGF Environmental Review Tool ([nmert.org](https://nmert.org)).

??? question "Why is it slow?"

    The server makes about one request per second, on purpose, to be polite to the site. `summarize_area`
    takes about one second per layer. The first call in a session also loads the catalog (up to nine
    requests).

??? question "Can several clients run the server at the same time?"

    Yes. Each client starts its own process. They share the rate limit and the save quota through files
    in `ENVIRODATA_CACHE_DIR`.

## Troubleshooting

??? failure "The server doesn't appear in my client"

    - Use an **absolute path** to the repository in `--from`.
    - Check that `uvx` is on the `PATH` your client uses (GUI apps often have a shorter `PATH`). If not,
      use the full path to `uvx`, or point the command at `.venv/bin/envirodata-mcp`.
    - Read the client's MCP log: the server prints its startup block and any configuration errors to
      stderr. An exit status of 2 means a configuration error.

??? failure "The account tools don't show up"

    Ask the agent to call `whoami`. Common causes:

    - `ENVIRODATA_ENV_FILE` is not an absolute path.
    - The file is readable by group or others: run `chmod 600` on it.
    - The file is a symlink, not a regular file, or is owned by another user.
    - The file has only one of the two keys.
    - Testing mode is on (`ENVIRODATA_TESTING=1`).

    Each of these gives an `ERROR:` or `warning:` line in the startup block.

??? failure "auth_failed, or the account tools turned off"

    Check the username and password. After 3 credential failures (or 5 failed logins in a row) the account
    tier stays off until the server restarts, to protect the account from being locked. `whoami` shows
    `account_disabled: true`. Fix the credentials and restart the client.

??? failure "The write tools don't show up"

    They need **both** `ENVIRODATA_ENABLE_WRITES=1` in the client's `env` block **and** a working account,
    with testing mode off. The startup line `tier writes: off: needs an account` means the flag is set but
    no account is configured.

??? failure "invalid_input: coordinates look swapped"

    Coordinates are **lon,lat**. In New Mexico, longitude is about −109 to −103 and latitude about 31 to
    37. Swap the numbers.

??? failure "aoi_too_large or too_large"

    Use a smaller AOI, fewer layers, or a bounding box instead of a very detailed polygon. The query limit
    is `ENVIRODATA_MAX_QUERY_AOI_KM2` (25,000 km² by default).

??? failure "A layer is blank in render_map"

    Check `invisible_layers` and `no_visible_features` in the result. Some layers, such as counties and
    interstate highways, have 0 opacity in the server's default style and never show. Others may simply
    have no features in view. See [Maps and downloads](../guide/maps-and-downloads.md#blank-layers).

??? failure "download_blocked"

    The site has disabled downloads for that layer. Contact [nhnm@unm.edu](mailto:nhnm@unm.edu) or the
    original data owner named in the layer's description.

??? failure "local_quota_exceeded"

    You've reached 10 saves in the last hour (shared by all local processes and by
    `download_project_file` and report PDFs), or a report-job limit. Wait and try again.

??? failure "confirmation_invalid"

    The token expired (after 10 minutes), was already used, or the arguments changed after the preview.
    Ask for a new preview.

??? failure "outcome_unknown"

    The write may or may not have happened. Follow the hint (for example, check `list_saved_maps`) before
    you try again with a new preview and approval. The server never retries a write on its own.

??? failure "File AOIs are refused"

    - Set `ENVIRODATA_FILES_DIR` (absolute path), and keep the file inside it.
    - For `.zip`, `.gpkg`, `.kml` and `.kmz`, install the extra: `uv pip install -e '.[files]'`.
    - Files can be at most 25 MB.
