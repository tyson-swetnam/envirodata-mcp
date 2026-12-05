# Error codes

A failed tool call returns `isError: true` and an `error` object with `code`, `message`, `retryable` and
`hint`. Some errors also carry `http_status`, `endpoint` (a template), `server_message` (the site's own
text, sanitized and capped at 300 characters) and `details`. See [Reading results](../guide/results.md#errors).

The hints below are the fixed texts the server returns. Messages are always written by the server, never
copied from the site.

## Input

| Code | Meaning | Hint |
|---|---|---|
| `invalid_input` | An argument is missing, malformed or out of range, or a combination is not allowed (for example both `layers` and `category`) | check the tool's input description and try again |
| `invalid_field` | A field name is not a field of this layer. `details` lists valid names | call get_layer_info to list valid field names |
| `invalid_filter` | A filter's field, operator or value is invalid (for example a text value for `greaterThan`) | check the filter field, operator and value; call get_layer_info for field names |
| `aoi_union_failed` | The parts of the AOI could not be merged | the AOI parts could not be merged; simplify the geometry or send one polygon |
| `aoi_too_large` | The AOI is larger than the tool allows | use a smaller area of interest |
| `too_large` | Too many layers, too large an area or too complex an AOI for one request. When the AOI is too complex for a URL, the hint is *"AOI too complex for a URL; simplify it or use a bbox"* | reduce the number of layers, the area or the AOI complexity |
| `not_found` | No such layer, id or uuid | check the layer, id or uuid; use search_layers to find layers |
| `unsafe_url` | A URL is not an EnviroData-NM URL, or a project file link falls outside the allowed pattern | only EnviroData-NM URLs are accepted |

## Site and network

Whether trying again may help is given per error in `retryable`.

| Code | Meaning | Hint |
|---|---|---|
| `download_blocked` | The site has disabled this layer's download | this layer's download is disabled by the site; contact nhnm@unm.edu or the original data owner |
| `ogc_exception` | The map service rejected the request | the map service rejected the request; try fewer layers or a smaller area |
| `bad_request` | The site rejected the request (HTTP 400) | the site rejected the request; check the inputs |
| `method_not_allowed` | The site rejected the request method | the site rejected the request method |
| `forbidden` | The resource is not available to this client (HTTP 403), or you lack edit rights | this resource is not available to this client |
| `empty_response` | The site returned an empty response | the site returned an empty response; try again later |
| `upstream_error` | The site returned an unexpected response | the site returned an unexpected response; try again later or simplify the request |
| `timeout` | The site was too slow to respond | the site is slow to respond; try again in a minute |
| `unavailable` | The site is temporarily unavailable | the site is temporarily unavailable; try again later |
| `unexpected_redirect` | The site redirected unexpectedly | the site redirected unexpectedly; try again later |

## Account

| Code | Meaning | Hint |
|---|---|---|
| `auth_required` | The resource needs a login and no account is configured | this resource needs an EnviroData-NM login; the user can configure ENVIRODATA_USERNAME and ENVIRODATA_PASSWORD in the MCP client settings (call whoami to see the account status) |
| `auth_failed` | The login failed. No detail is given, by design | the login failed; the user should check the configured credentials (call whoami for status) |
| `session_expired` | The session could not be renewed | the EnviroData-NM session could not be renewed; try again in a minute |

## Safety and quotas

| Code | Meaning | Hint |
|---|---|---|
| `forbidden_by_policy` | The request is not permitted by the server's safety policy (for example an endpoint outside the allowlist) | this request is not permitted by the server's safety policy |
| `local_quota_exceeded` | A local quota was reached: 10 saves per hour, or 1 running / 5 per hour report jobs | wait and try again later |

## Write confirmation

| Code | Meaning | Hint |
|---|---|---|
| `confirmation_required` | The write needs confirmation, or the user declined or dismissed the elicitation prompt (the token is then used up) | call again with confirm=true and the confirmation token |
| `confirmation_invalid` | The token is missing, expired, already used, or doesn't match the tool, arguments or request | request a new preview |
| `confirmation_unavailable` | The elicitation prompt failed in transit (the token stays valid), or the client declared elicitation over a connection that can't carry it | this action needs a client that supports elicitation |
| `outcome_unknown` | A write may or may not have happened (timeout or an unclear answer). It is **never** retried automatically | the outcome is unknown; check the current state before retrying |

For `outcome_unknown`, the tool's own hint says exactly what to check (for example `list_saved_maps`)
before you try again with a new preview and approval.

## Request budget

When a tool call reaches its request budget (`ENVIRODATA_MAX_REQUESTS_PER_CALL`), tools that can return
partial results do so, with `truncated: true` and a warning (for example `summarize_area` lists the layers
it didn't reach in `not_queried`). Tools that can't return partial results fail with `too_large`, the
message *"request budget of N requests per call reached"* and the hint *"reduce the number of layers or
merge the AOI parts"*.
