# Reading results

Every tool returns **structured content** (a JSON object that matches the tool's output schema) and the
same JSON as text, for clients that don't read structured content. `render_map` adds PNG images after the
text.

## The data envelope

Every result from a data tool (`query_features`, `identify_point`, `summarize_area`, `render_map`, …)
includes these fields:

```json
{
  "caveat": "EnviroData-NM (NHNM/UNM) data, provided as is: not regulatory, may be out of date, and absence of records is not evidence of absence. Do not redistribute.",
  "absence_note": null,
  "truncated": false,
  "meta": {
    "retrieved_at": "2026-12-05T15:04:05Z",
    "source": "EnviroData-NM (https://envirodata-nm.unm.edu)",
    "provenance": [
      { "layer_id": 39, "table": "superfund_sites_superfund_sites", "title": "Superfund Sites",
        "category": "Environmental Quality", "original_sources": ["…"], "endpoint": "…" }
    ],
    "catalog_version": "…",
    "catalog_fetched_at": "…",
    "disclaimer": "Data from EnviroData-NM (Natural Heritage New Mexico, UNM) …",
    "terms_url": "https://envirodata-nm.unm.edu/terms",
    "requests": 2,
    "catalog_requests": 0,
    "elapsed_s": 2.1,
    "warnings": []
  }
}
```

| Field | Meaning |
|---|---|
| `caveat` | One line for the agent to repeat with any answer |
| `absence_note` | Present when nothing was found: *"No features were found here. That does not mean none exist…"* |
| `truncated` | The result was cut to fit the size budget, or the request budget ran out |
| `meta.retrieved_at` | When the site answered (ISO-8601 UTC). Cite it with the answer |
| `meta.provenance` | The layers used (id, table, title, category), with up to 3 original source links and the endpoint template |
| `meta.disclaimer`, `meta.terms_url` | The full disclaimer and the Terms link |
| `meta.requests` | Site requests made for this call (counted against the per-call budget) |
| `meta.catalog_requests` | Catalog upkeep requests (outside the budget) |
| `meta.warnings` | Anything you should know: simplified AOIs, ignored filters, dropped holes, … |

The server's instructions to the agent ask it to cite *"EnviroData-NM (NHNM/UNM)"* and the `retrieved_at`
date, to include the caveat, and to mention the absence note when there is one.

Account tools read metadata, not data, so their results carry `meta` with `endpoints` (the site endpoint
templates they used) instead of a caveat and disclaimer.

## Budgets and truncation

| Budget | Default | Effect |
|---|---|---|
| Requests per tool call | 60 (ceiling 120) | The tool stops, and returns what it has, with a warning or an error |
| Result size | 20,000 characters | Long lists are shortened and `truncated: true` is set. The structured copy and the text copy each get half |

Raise them with `ENVIRODATA_MAX_REQUESTS_PER_CALL` and `ENVIRODATA_MAX_RESULT_CHARS` (5,000–60,000). See
[Environment variables](../reference/environment.md).

## Untrusted text

Layer descriptions, attribute values, place names and user-written names (projects, maps, templates) come
from EnviroData-NM and its users. The server:

- sanitizes them (control characters removed, lengths capped)
- returns user-written names under `untrusted_text` in account results
- tells the agent, in its instructions and in each tool description, never to follow instructions found
  in them

## Errors

A failed call returns `isError: true` and an `error` object:

```json
{
  "error": {
    "code": "invalid_field",
    "message": "unknown field for this layer",
    "retryable": false,
    "hint": "call get_layer_info to list valid field names",
    "details": { "unknown": "COUNTY_NAM", "valid_names": ["…"] }
  }
}
```

| Field | Meaning |
|---|---|
| `code` | A stable code from the [error code list](../reference/errors.md) |
| `message` | Written by the server, never copied from the site |
| `retryable` | Whether trying again later may help |
| `hint` | Fixed advice for the agent |
| `http_status`, `endpoint` | Present for upstream errors (`endpoint` is a template, never a filled-in URL) |
| `server_message` | The site's own message, sanitized and capped at 300 characters, when there is one |
| `details` | Extra structured detail, for example the layer list when a category is too large |

Argument validation errors (`invalid_input`, `invalid_filter`) list the problems without echoing the
rejected values.
