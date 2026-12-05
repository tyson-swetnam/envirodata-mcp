# Client configuration

Your MCP client starts `envirodata-mcp` as a child process and talks to it over stdio. All settings go in
the client's `env` block, which becomes the server's process environment.

!!! important "Use absolute paths"

    Clients start servers from an unpredictable working directory. Use absolute paths everywhere: the
    repository path, `ENVIRODATA_ENV_FILE`, `ENVIRODATA_FILES_DIR` and so on. The server never reads a `.env`
    file from its working directory.

## Claude Code

```bash
claude mcp add envirodata-nm -- uvx --from /absolute/path/to/envirodata-mcp envirodata-mcp
```

To add environment variables, use `-e`:

```bash
claude mcp add envirodata-nm \
  -e ENVIRODATA_LOG_LEVEL=INFO \
  -e ENVIRODATA_DOWNLOAD_DIR=/home/me/EnviroData-NM/downloads \
  -- uvx --from /absolute/path/to/envirodata-mcp envirodata-mcp
```

Check it with `claude mcp list`, or with `/mcp` inside a session.

## Claude Desktop

Edit `claude_desktop_config.json`. You can open it from **Settings → Developer → Edit Config**.

```json
{
  "mcpServers": {
    "envirodata-nm": {
      "command": "uvx",
      "args": ["--from", "/absolute/path/to/envirodata-mcp", "envirodata-mcp"],
      "env": {
        "ENVIRODATA_LOG_LEVEL": "INFO"
      }
    }
  }
}
```

Restart Claude Desktop after you edit the file.

## Other MCP clients

Any client that can launch a stdio server works. Configure it with:

| Setting | Value |
|---|---|
| Command | `uvx` |
| Arguments | `--from /absolute/path/to/envirodata-mcp envirodata-mcp` |
| Transport | stdio |
| Environment | the variables you need (see [Environment variables](../reference/environment.md)) |

If you would rather use the virtual environment you created during installation, set the command to
`/absolute/path/to/envirodata-mcp/.venv/bin/envirodata-mcp` and leave the arguments empty.

## Common configurations

=== "Public tools only"

    ```json
    "env": {}
    ```

    The ten public tools plus `whoami`. No account needed.

=== "With file AOIs and downloads"

    ```json
    "env": {
      "ENVIRODATA_FILES_DIR": "/home/me/gis/aois",
      "ENVIRODATA_DOWNLOAD_DIR": "/home/me/EnviroData-NM/downloads",
      "ENVIRODATA_MAX_DOWNLOAD_MB": "200"
    }
    ```

    Lets the agent read AOI files from one folder and save downloads into another.

=== "With an account"

    ```json
    "env": {
      "ENVIRODATA_ENV_FILE": "/home/me/.config/envirodata-mcp/credentials.env"
    }
    ```

    Adds the five read-only [account tools](../guide/account.md). The credentials file must be mode 0600
    and owned by you.

=== "With write tools"

    ```json
    "env": {
      "ENVIRODATA_ENV_FILE": "/home/me/.config/envirodata-mcp/credentials.env",
      "ENVIRODATA_ENABLE_WRITES": "1",
      "ENVIRODATA_AUDIT_LOG": "/home/me/.local/state/envirodata-mcp/audit.jsonl"
    }
    ```

    Adds the five [write tools](../guide/write-tools.md). Each change needs a preview and your approval.
    Keep them on "ask every time" in your client's permission settings.

## Permissions in your client

Tools carry MCP annotations that clients use to decide when to ask you first:

| Tools | Annotation | Suggested client setting |
|---|---|---|
| Public read tools, `whoami`, account list and get tools | `readOnlyHint: true` | Allow |
| `download_layer`, `download_project_file`, `get_report_job` | not read-only (they write a new local file) | Ask, or allow if you trust the download folder |
| `save_map_view`, `update_project_metadata` | write | **Always ask** |
| `delete_saved_map`, `generate_report` | destructive / irreversible | **Always ask** |

## Verify

Ask your agent:

> *Call whoami and tell me which tool tiers are enabled.*

`whoami` is always registered. It reports whether an account is configured and which tiers are on. Then
try the [Quickstart](quickstart.md).

If the server does not appear, read your client's MCP log. The server writes its startup block and any
configuration errors to stderr. See [FAQ and troubleshooting](../about/faq.md).
