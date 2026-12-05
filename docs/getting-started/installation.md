# Installation

## Requirements

| Requirement | Notes |
|---|---|
| Python ≥ 3.11 | `requires-python = ">=3.11"` |
| [uv](https://docs.astral.sh/uv/getting-started/installation/) | Manages the virtual environment and provides `uvx` |
| Git | To clone the repository |

The runtime dependencies are installed automatically: the `mcp` 2.x SDK, `httpx`, `pydantic`, `shapely`,
`pyproj`, `numpy`, `pillow` and `python-dotenv`.

## Install from source

The package is not published to PyPI. Clone the repository and install it in editable mode:

```bash
git clone https://github.com/tyson-swetnam/envirodata-mcp.git
cd envirodata-mcp
uv venv
uv pip install -e '.[dev]'
```

Check the install by running the unit tests. They are fully mocked and never touch the network:

```bash
uv run pytest -q
uv run ruff check
```

!!! note "Repository access"

    The repository is private while NHNM reviews whether a public repository is acceptable under the
    EnviroData-NM Terms. If the clone fails, ask the maintainer for access.

## Optional extras

| Extra | Install | Adds |
|---|---|---|
| `dev` | `uv pip install -e '.[dev]'` | `pytest`, `pytest-asyncio`, `respx`, `ruff` |
| `files` | `uv pip install -e '.[files]'` | [pyogrio](https://pyogrio.readthedocs.io), for zipped shapefiles (`.zip`), `.gpkg`, `.kml` and `.kmz` [file AOIs](../guide/areas-of-interest.md#file) |

File AOIs in `.geojson` or `.json` work without the `files` extra. Without it, other formats give an
`invalid_input` error that names the extra.

## Run the server by hand

You rarely need to, because your MCP client starts the server. To check that it starts:

```bash
uv run envirodata-mcp
```

The server speaks MCP over **stdio**: it waits for protocol messages on stdin, so nothing appears on
stdout. Logs go to **stderr**, starting with a block that lists each tool tier and whether it is on.
Press ++ctrl+c++ to stop it.

With the default configuration, the startup block on stderr looks like this:

```text
envirodata-mcp startup
  origin: https://envirodata-nm.unm.edu
  testing mode: off (default)
  tier public: on
  tier account: off (no credentials) (credentials: none)
  tier writes: off (ENVIRODATA_ENABLE_WRITES=0, default)
  write options: delete any saved map off (default); audit log off
  tier project writes: not shipped in v1 (default)
  hidden tables: off (default)
  catalog disk cache: off (default)
  rate: 1 req/s; budget 60 req/call; result budget 20000 chars
```

It shows where each flag came from, but never credential values. Configuration errors and warnings are
printed as `ERROR:` and `warning:` lines at the end. See [Environment variables](../reference/environment.md).

## Next step

[Configure your MCP client :octicons-arrow-right-24:](configuration.md)
