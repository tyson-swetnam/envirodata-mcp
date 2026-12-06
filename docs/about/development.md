# Development

## Setup

```bash
git clone https://github.com/tyson-swetnam/envirodata-mcp.git
cd envirodata-mcp
uv venv
uv pip install -e '.[dev]'        # add ,files for pyogrio
```

## Unit tests

```bash
uv run pytest -q
uv run ruff check
```

- The unit tests are fully mocked with [respx](https://lundberg.github.io/respx/). A guard fixture blocks
  any real network access.
- Committed fixtures under `tests/fixtures/synthetic/` are hand-written and labelled `"synthetic": true`.
  They contain no site content, and a test checks that.
- `pytest` skips tests marked `live` by default (`addopts = "-m 'not live'"`).

## Live tests

The live tests run against the real site. Run them sparingly, with the site operators' tolerance in
mind.

=== "Public smoke tests"

    ```bash
    ENVIRODATA_LIVE=1 uv run pytest -m live tests/live
    ```

    About 40 public requests in total at 1 request/second. The tests share one server, so the catalog is
    built once.

=== "Account (M2)"

    ```bash
    ENVIRODATA_LIVE=1 ENVIRODATA_LIVE_AUTH=1 \
    ENVIRODATA_ENV_FILE=/absolute/path/to/envirodata.env \
    uv run pytest -m live tests/live/test_live_account.py
    ```

    About 12 read-only requests and a 61-second pause between two logins. It covers login, re-login, the
    account tools and logout, and scans every tool result and stderr for the username, email addresses and
    the session cookie.

=== "Writes (M3)"

    ```bash
    ENVIRODATA_LIVE=1 ENVIRODATA_LIVE_AUTH=1 ENVIRODATA_LIVE_WRITES=1 \
    ENVIRODATA_ENV_FILE=/absolute/path/to/envirodata.env \
    uv run pytest -m live tests/live/test_live_writes.py
    ```

    A saved-map round trip **against your account** (about 18 requests). It saves a temporary map named
    `mcp-live-test (temporary)` (preview, then confirm), reads it through an anonymous server, finds it in
    `list_saved_maps`, deletes it (preview, then confirm) and checks that it is gone, with the same PII
    scan. If anything fails after the map was saved, cleanup deletes it; if even that fails, the test says
    so and you should delete the map on the projects page. No report job, project or template is touched.

## Catalog script

```bash
python3 -I scripts/build_catalog.py -o docs/catalog/layers.json
```

Rebuilds the metadata catalog (9 public GET requests at 1 request/second) with the same builder the server
uses. The output is site content written by NHNM, so it is git-ignored and not published.

## Documentation

This site is built with [MkDocs](https://www.mkdocs.org) and
[Material for MkDocs](https://squidfunk.github.io/mkdocs-material/). The sources are in `docs/`, and the
configuration is in `mkdocs.yml`.

```bash
uv venv .venv-docs
uv pip install -p .venv-docs -r requirements-docs.txt
.venv-docs/bin/mkdocs serve        # live preview at http://127.0.0.1:8000
.venv-docs/bin/mkdocs build        # strict build into site/
```

The [tool reference](../reference/tools.md) is generated from the server's own schemas. Regenerate it
after changing a tool's arguments or description:

```bash
uv run python -I scripts/gen_tool_docs.py          # rewrite docs/reference/tools.md
uv run python -I scripts/gen_tool_docs.py --check  # exit 1 if it is out of date
```

The GitHub Actions workflow `.github/workflows/docs.yml` builds the site on every pull request that touches
the docs, and deploys it to GitHub Pages on pushes to `master`.

The internal design document (`docs/mcp-design.md`) and the site evaluations (`docs/evaluation*.md`) stay
in the repository and are excluded from the published site.

## Conventions

- Python ≥ 3.11, line length 120, Ruff rules `E F W I B UP S SIM`.
- Tool descriptions are pinned against the design document by `tests/unit/test_tool_descriptions.py`;
  change both together.
- With writes off, the tool list must stay identical to M2 (`tests/unit/test_m3_flags_off.py`).
- Never commit credentials, session material, captures or site content. `.gitignore` covers `.env`,
  cookie jars, `captures/`, `tests/fixtures/recorded/` and `docs/catalog/layers.json`.
