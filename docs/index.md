---
hide:
  - navigation
---

# envirodata-mcp

**Ask an AI agent about New Mexico's environment, and get answers from live EnviroData-NM data.**

`envirodata-mcp` is a single-user [Model Context Protocol](https://modelcontextprotocol.io) (MCP) server.
It connects an MCP client such as Claude Desktop or Claude Code to
[EnviroData-NM](https://envirodata-nm.unm.edu), the environmental data portal of Natural Heritage New Mexico
(NHNM) at the University of New Mexico. Your agent can then search the portal's map layers, query features,
screen an area across many layers, draw overview maps and fetch official downloads.

<div class="grid cards" markdown>

-   :material-rocket-launch-outline:{ .lg .middle } **Get started in minutes**

    ---

    Install with `uv`, add one block to your MCP client's config, and ask your first question.

    [:octicons-arrow-right-24: Installation](getting-started/installation.md)

-   :material-tools:{ .lg .middle } **21 tools, 6 resources**

    ---

    Ten public tools, `whoami`, five read-only account tools and five opt-in write tools.

    [:octicons-arrow-right-24: Tool reference](reference/tools.md)

-   :material-shape-polygon-plus:{ .lg .middle } **Flexible areas of interest**

    ---

    Bounding boxes, buffered points and lines, GeoJSON, shapefiles and other files, or one of your
    EnviroData-NM projects.

    [:octicons-arrow-right-24: Areas of interest](guide/areas-of-interest.md)

-   :material-shield-check-outline:{ .lg .middle } **Safe by default**

    ---

    Read-only on the site unless you opt in. Polite rate limits, PII scrubbing, and a preview plus your
    approval before any change.

    [:octicons-arrow-right-24: Security and privacy](about/security-privacy.md)

</div>

## What you can ask

> *"What permitted facilities and impaired streams are within half a mile of 35.0844, −106.6504?"*
>
> *"Which county, watershed and ecoregion is Taos Ski Valley in?"*
>
> *"Count the oil and gas wells in Eddy County by status."*
>
> *"Draw a map of wetlands and riparian areas around Bosque del Apache."*
>
> *"Give me the official download link for the statewide Superfund Sites layer."*

Behind each answer the agent calls tools such as `geocode_place`, `identify_point`, `summarize_area`,
`query_features` and `render_map`. Every data result includes the source, the time it was retrieved and a
one-line caveat for the agent to repeat. See the [Quickstart](getting-started/quickstart.md) for complete
examples.

## How it works

```mermaid
flowchart LR
    U([You]) --> C[MCP client<br/>Claude Desktop / Claude Code]
    C <-- "stdio (MCP)" --> S[envirodata-mcp<br/>on your computer]
    S -- "live HTTPS, ~1 req/s" --> E[(EnviroData-NM<br/>envirodata-nm.unm.edu)]
    S -. "optional, explicit saves" .-> D[/Your download folder/]
```

- **A live proxy for one user.** Every data result comes from a live request made for that tool call. No
  rows, features, images or files are cached or mirrored. Only layer metadata is kept in memory.
- **Polite to the site.** About one request per second, shared by every server process on your computer.
  Each tool call has a request budget, and only safe requests are retried.
- **Read-only unless you opt in.** The public tools need no account. Account tools only read. The five
  write tools are registered only when you set `ENVIRODATA_ENABLE_WRITES=1`, and each change needs a preview
  and your approval.

## Feature tiers

| Tier | Tools | Needs |
|---|---|---|
| **Public** | `search_layers`, `get_layer_info`, `query_features`, `get_field_values`, `identify_point`, `summarize_area`, `geocode_place`, `download_layer`, `get_saved_map`, `render_map` | Nothing |
| **Status** | `whoami` | Nothing (always registered) |
| **Account** (read-only) | `list_projects`, `get_project`, `download_project_file`, `list_report_templates`, `list_saved_maps` | An EnviroData-NM account |
| **Writes** (opt-in) | `save_map_view`, `delete_saved_map`, `update_project_metadata`, `generate_report`, `get_report_job` | An account **and** `ENVIRODATA_ENABLE_WRITES=1` |

!!! warning "Data terms"

    EnviroData-NM data are provided "as is" and "on loan" by NHNM and its data partners. They are not
    regulatory and may be out of date, and **absence of evidence is not evidence of absence**. The site's
    Terms say: *"Under no circumstances are data to be distributed in any fashion to outside parties."*
    Keep the caveat with any answer you share, and don't redistribute the data.
    [Read more](about/data-terms.md).

!!! note "Project status"

    Version 0.1.0 covers milestones M1a, M1b, M2 and M3. The package is not published to PyPI.
    `envirodata-mcp` is an independent client. It is not an official NHNM product.
