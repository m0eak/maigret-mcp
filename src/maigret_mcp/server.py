"""MCP server exposing safe Maigret search tools over Streamable HTTP."""

from __future__ import annotations

import asyncio
import os
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from pydantic import Field

try:
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:  # pragma: no cover - fallback for older/newer SDK layouts
    ToolError = ValueError  # type: ignore[misc, assignment]

from . import __version__
from .middleware import ASGIApp, SecurityAndHealthMiddleware
from .runner import (
    DEFAULT_PROCESS_TIMEOUT,
    default_reports_dir,
    delete_report_file,
    list_report_entries,
    list_report_files,
    read_report_file,
    run_maigret_async,
    run_stats_async,
)

ReportFormat = Literal["txt", "html", "pdf", "csv", "json"]


def env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def env_int(name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    return max(minimum, min(maximum, value))


_search_semaphore: asyncio.Semaphore | None = None
_search_semaphore_limit: int | None = None


def _get_search_semaphore() -> asyncio.Semaphore:
    global _search_semaphore, _search_semaphore_limit
    limit = env_int("MAIGRET_MCP_MAX_CONCURRENCY", 2, minimum=1, maximum=16)
    if _search_semaphore is None or _search_semaphore_limit != limit:
        _search_semaphore = asyncio.Semaphore(limit)
        _search_semaphore_limit = limit
    return _search_semaphore


# mcp 2.x: FastMCP renamed to MCPServer; host/port/streamable_http_path/
# stateless_http/json_response moved from the constructor to streamable_http_app()/run().
# MCP_* env vars are no longer auto-read; we keep the same env-var contract
# (MCP_HOST/MCP_PORT/MCP_PATH/MCP_STATELESS_HTTP/MCP_JSON_RESPONSE) and pass
# the resolved values ourselves.
mcp = MCPServer("maigret-mcp", version=__version__)


async def _run_search(
    usernames: list[str],
    *,
    report_formats: list[ReportFormat] | None,
    top_sites: int,
    all_sites: bool,
    timeout: int,
    retries: int,
    tags: str | None,
    exclude_tags: str | None,
    sites: list[str] | None,
    with_domains: bool,
    no_recursion: bool,
    no_extracting: bool,
    print_errors: bool,
    proxy: str | None,
) -> dict[str, Any]:
    process_timeout = env_int(
        "MAIGRET_MCP_PROCESS_TIMEOUT",
        DEFAULT_PROCESS_TIMEOUT,
        minimum=30,
        maximum=3600,
    )
    try:
        async with _get_search_semaphore():
            result = await run_maigret_async(
                usernames,
                report_formats=report_formats or ["txt", "html", "json"],
                top_sites=top_sites,
                all_sites=all_sites,
                timeout=timeout,
                retries=retries,
                tags=tags,
                exclude_tags=exclude_tags,
                sites=sites,
                with_domains=with_domains,
                no_recursion=no_recursion,
                no_extracting=no_extracting,
                print_errors=print_errors,
                proxy=proxy,
                process_timeout=process_timeout,
            )
    except ValueError as exc:
        raise ToolError(str(exc)) from exc

    return {
        "run_id": result.run_id,
        "usernames": result.usernames,
        "return_code": result.return_code,
        "timed_out": result.timed_out,
        "reports": result.reports,
        "parsed_results": result.parsed_results,
        "parsed_accounts": result.parsed_accounts,
        "stdout_tail": result.stdout,
        "stderr_tail": result.stderr,
    }


@mcp.tool()
async def search_username(
    username: Annotated[str, Field(description="Target username to search (1-128 chars, cannot start with '-').")],
    report_formats: Annotated[
        list[ReportFormat] | None,
        Field(description="Report formats to generate. Defaults to ['txt', 'html', 'json']."),
    ] = None,
    top_sites: Annotated[
        int,
        Field(description="Number of top-ranked sites to check (ignored if all_sites=True). Defaults to 500."),
    ] = 500,
    all_sites: Annotated[
        bool,
        Field(description="Search all sites in the Maigret database. Slow; prefer top_sites or tags unless needed."),
    ] = False,
    timeout: Annotated[int, Field(description="Per-site HTTP timeout in seconds (1-180).")] = 30,
    retries: Annotated[int, Field(description="Retry attempts for failed site requests (0-5).")] = 1,
    tags: Annotated[
        str | None,
        Field(description="Comma-separated site tags to include (e.g. 'coding,photo,us')."),
    ] = None,
    exclude_tags: Annotated[
        str | None,
        Field(description="Comma-separated site tags to exclude."),
    ] = None,
    sites: Annotated[
        list[str] | None,
        Field(description="Specific site names to check (e.g. ['GitHub', 'Reddit'])."),
    ] = None,
    with_domains: Annotated[bool, Field(description="Enable domain checking alongside site checks.")] = False,
    no_recursion: Annotated[bool, Field(description="Disable recursive searching for newly discovered usernames.")] = False,
    no_extracting: Annotated[bool, Field(description="Disable extracting additional profile metadata from pages.")] = False,
    print_errors: Annotated[bool, Field(description="Include site check errors in stdout.")] = False,
    proxy: Annotated[
        str | None,
        Field(description="Optional runtime proxy URL (http://, https://, socks4://, socks5://)."),
    ] = None,
) -> dict[str, Any]:
    """Search one username with Maigret and generate isolated reports."""
    return await _run_search(
        [username],
        report_formats=report_formats,
        top_sites=top_sites,
        all_sites=all_sites,
        timeout=timeout,
        retries=retries,
        tags=tags,
        exclude_tags=exclude_tags,
        sites=sites,
        with_domains=with_domains,
        no_recursion=no_recursion,
        no_extracting=no_extracting,
        print_errors=print_errors,
        proxy=proxy,
    )


@mcp.tool()
async def search_usernames(
    usernames: Annotated[list[str], Field(description="List of 1-20 usernames to search in a single Maigret run.")],
    report_formats: Annotated[
        list[ReportFormat] | None,
        Field(description="Report formats to generate. Defaults to ['txt', 'html', 'json']."),
    ] = None,
    top_sites: Annotated[
        int,
        Field(description="Number of top-ranked sites to check (ignored if all_sites=True). Defaults to 500."),
    ] = 500,
    all_sites: Annotated[
        bool,
        Field(description="Search all sites in the Maigret database. Slow; prefer top_sites or tags unless needed."),
    ] = False,
    timeout: Annotated[int, Field(description="Per-site HTTP timeout in seconds (1-180).")] = 30,
    retries: Annotated[int, Field(description="Retry attempts for failed site requests (0-5).")] = 1,
    tags: Annotated[
        str | None,
        Field(description="Comma-separated site tags to include (e.g. 'coding,photo,us')."),
    ] = None,
    exclude_tags: Annotated[
        str | None,
        Field(description="Comma-separated site tags to exclude."),
    ] = None,
    sites: Annotated[
        list[str] | None,
        Field(description="Specific site names to check (e.g. ['GitHub', 'Reddit'])."),
    ] = None,
    with_domains: Annotated[bool, Field(description="Enable domain checking alongside site checks.")] = False,
    no_recursion: Annotated[bool, Field(description="Disable recursive searching for newly discovered usernames.")] = False,
    no_extracting: Annotated[bool, Field(description="Disable extracting additional profile metadata from pages.")] = False,
    print_errors: Annotated[bool, Field(description="Include site check errors in stdout.")] = False,
    proxy: Annotated[
        str | None,
        Field(description="Optional runtime proxy URL (http://, https://, socks4://, socks5://)."),
    ] = None,
) -> dict[str, Any]:
    """Search multiple usernames with Maigret and generate isolated reports."""
    return await _run_search(
        usernames,
        report_formats=report_formats,
        top_sites=top_sites,
        all_sites=all_sites,
        timeout=timeout,
        retries=retries,
        tags=tags,
        exclude_tags=exclude_tags,
        sites=sites,
        with_domains=with_domains,
        no_recursion=no_recursion,
        no_extracting=no_extracting,
        print_errors=print_errors,
        proxy=proxy,
    )


@mcp.tool()
async def maigret_stats() -> dict[str, Any]:
    """Return Maigret database statistics."""
    return await run_stats_async()


@mcp.tool()
async def list_reports(
    limit: Annotated[int, Field(description="Maximum number of most-recent report files to return (1-500).")] = 100,
) -> dict[str, Any]:
    """List generated report files in the configured reports directory (newest first)."""
    safe_limit = max(1, min(500, limit))
    reports_dir = default_reports_dir()
    reports_dir.mkdir(parents=True, exist_ok=True)
    return {
        "reports_dir": str(reports_dir),
        "reports": list_report_files(reports_dir, limit=safe_limit),
        "entries": list_report_entries(reports_dir, limit=safe_limit),
    }


@mcp.tool()
async def read_report(
    report_path: Annotated[
        str,
        Field(description="Path to a report file returned by search_* or list_reports (relative or inside reports_dir)."),
    ],
    max_bytes: Annotated[
        int,
        Field(description="Maximum bytes to read from text-based reports (1-2000000). Defaults to 200000."),
    ] = 200_000,
) -> dict[str, Any]:
    """Read the content of a generated report file safely within the reports directory."""
    try:
        return read_report_file(report_path, max_bytes=max_bytes)
    except (ValueError, FileNotFoundError) as exc:
        raise ToolError(str(exc)) from exc


@mcp.tool()
async def delete_report(
    report_path: Annotated[
        str,
        Field(description="Path to a report file to delete (relative or inside reports_dir)."),
    ],
) -> dict[str, Any]:
    """Delete a generated report file inside the configured reports directory."""
    try:
        return delete_report_file(report_path)
    except (ValueError, FileNotFoundError) as exc:
        raise ToolError(str(exc)) from exc


def create_http_app(
    *,
    streamable_http_path: str | None = None,
    stateless_http: bool | None = None,
    json_response: bool | None = None,
    auth_token: str | None = None,
) -> ASGIApp:
    """Build the Streamable HTTP ASGI app wrapped with /healthz and optional Bearer auth."""
    resolved_path = streamable_http_path or os.environ.get("MCP_PATH", "/mcp")
    resolved_stateless = env_bool("MCP_STATELESS_HTTP", True) if stateless_http is None else stateless_http
    resolved_json = env_bool("MCP_JSON_RESPONSE", True) if json_response is None else json_response
    resolved_token = os.environ.get("MCP_AUTH_TOKEN") if auth_token is None else auth_token
    resolved_host = os.environ.get("MCP_HOST", "0.0.0.0")

    # mcp 2.x auto-enables DNS-rebinding protection when the host argument is a
    # loopback address, restricting Host headers to 127.0.0.1/localhost/::1. The
    # listener address is decided by uvicorn (MCP_HOST), so pass it through here:
    # with the default 0.0.0.0 the protection stays off and LAN/reverse-proxy
    # clients work; with MCP_HOST=127.0.0.1 it is enabled, which is what we want.
    base_app = mcp.streamable_http_app(
        streamable_http_path=resolved_path,
        stateless_http=resolved_stateless,
        json_response=resolved_json,
        host=resolved_host,
    )
    return SecurityAndHealthMiddleware(base_app, auth_token=resolved_token)


def main() -> None:
    import uvicorn

    host = os.environ.get("MCP_HOST", "0.0.0.0")
    port = int(os.environ.get("MCP_PORT", "8000"))
    app = create_http_app()
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main()