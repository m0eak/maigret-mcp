# maigret-mcp

Dockerized **Streamable HTTP MCP server** wrapping [Maigret](https://github.com/soxoj/maigret) for username OSINT searches.

## Features

- Run Maigret in a containerized environment as a non-root user
- Expose MCP over Streamable HTTP at `/mcp` and health checks at `/healthz`
- Optional Bearer token authentication via `MCP_AUTH_TOKEN`
- Search one or multiple usernames with isolated per-run report directories
- Generate TXT / HTML / PDF / CSV / JSON reports
- Return structured JSON account summaries alongside TXT URL summaries
- Read and delete generated reports safely over MCP without host filesystem access
- Enforce concurrency limits and graceful subprocess timeout handling
- Restrict output and file access to an internal `reports/` directory
- Avoid storing secrets in the repository

## Security notes

This project does **not** include API keys, tokens, cookies, proxy credentials, or other secrets.

By default, potentially sensitive or high-risk Maigret options are disabled in the MCP wrapper:

- `--ai`
- `--cloudflare-bypass`
- `--tor-proxy`
- `--i2p-proxy`
- arbitrary output paths

When exposing the server beyond `localhost`, set `MCP_AUTH_TOKEN` so clients must send `Authorization: Bearer <token>`.

Use this tool only for public information discovery and follow applicable laws and platform terms.

## Quick start

```bash
docker run --rm \
  -p 8000:8000 \
  -e PUID=1000 \
  -e PGID=1000 \
  -v "${PWD}/reports:/app/reports" \
  m0eak/maigret-mcp:latest
```

MCP endpoint:

```text
http://localhost:8000/mcp
```

Health check endpoint:

```text
http://localhost:8000/healthz
```

## Docker Compose

```bash
docker compose up -d
```

For local development build:

```bash
docker compose --profile build up --build
```

## MCP client config example

Use URL-based Streamable HTTP configuration:

```json
{
  "mcpServers": {
    "maigret-mcp": {
      "url": "http://localhost:8000/mcp"
    }
  }
}
```

If `MCP_AUTH_TOKEN` is configured, pass the `Authorization: Bearer <token>` header in your MCP client configuration.

## Runtime environment

| Variable | Default | Description |
| --- | --- | --- |
| `MCP_HOST` | `0.0.0.0` | Bind address inside the container |
| `MCP_PORT` | `8000` | Streamable HTTP port |
| `MCP_PATH` | `/mcp` | MCP endpoint path |
| `MCP_STATELESS_HTTP` | `true` | Run Streamable HTTP in stateless mode |
| `MCP_JSON_RESPONSE` | `true` | Prefer JSON responses instead of SSE event streams |
| `MCP_AUTH_TOKEN` | *(empty)* | Optional Bearer token required for non-`/healthz` HTTP requests |
| `MAIGRET_MCP_REPORTS_DIR` | `/app/reports` | Report output directory |
| `MAIGRET_MCP_MAX_CONCURRENCY` | `2` | Maximum concurrent Maigret search processes (1-16) |
| `MAIGRET_MCP_PROCESS_TIMEOUT` | `900` | Per-run subprocess timeout in seconds (30-3600) |
| `PUID` | `1000` | Container uid that runs Maigret and owns `/app/reports` |
| `PGID` | `1000` | Container gid that runs Maigret and owns `/app/reports` |

### PUID / PGID

The image starts as root only long enough to align the `appuser` uid/gid with
`PUID`/`PGID`, `chown -R` the reports directory, and then drop privileges with
`gosu`. Set them to the uid/gid that owns the host directory, otherwise Maigret
cannot create run directories.

On Unraid the appdata directory is normally owned by `nobody:users` (`99:100`),
so use `PUID=99` and `PGID=100` there.

> **Note (mcp SDK 2.x):** `MCP_HOST` is also passed to the SDK's
> `streamable_http_app(host=...)`. With a loopback value the SDK enables
> DNS-rebinding protection and only accepts `127.0.0.1`/`localhost` Host headers
> (everything else gets HTTP 421). Leave it at `0.0.0.0` when serving other
> machines or a reverse proxy.

## Tools

### `search_username`

Search a single username in an isolated run directory and return parsed accounts, URLs, and report paths.

### `search_usernames`

Search multiple usernames (up to 20) in one Maigret run.

### `maigret_stats`

Return Maigret database statistics.

### `list_reports`

List generated report files (newest first) with relative paths, sizes, and modification timestamps.

### `read_report`

Read a generated text report (`txt`, `json`, `csv`, `html`) safely within `MAIGRET_MCP_REPORTS_DIR`.

### `delete_report`

Delete a generated report file safely within `MAIGRET_MCP_REPORTS_DIR`.

## Development

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -e .
python -m maigret_mcp.server
```

Run unit tests:

```bash
PYTHONPATH=src python -m unittest discover -s tests -v
```