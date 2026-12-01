"""Safe Maigret CLI runner for the MCP server."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Literal

ReportFormat = Literal["txt", "html", "pdf", "csv", "json"]

REPORT_FORMAT_FLAGS: dict[str, list[str]] = {
    "txt": ["-T"],
    "html": ["-H"],
    "pdf": ["-P"],
    "csv": ["-C"],
    "json": ["-J", "simple"],
}

DEFAULT_MAX_SITES = 20000
DEFAULT_PROCESS_TIMEOUT = 900
TEXT_REPORT_EXTENSIONS = {".txt", ".json", ".csv", ".html", ".htm", ".md"}

SAFE_USERNAME_RE = re.compile(r"^[^\x00\r\n]{1,128}$")
SAFE_SITE_RE = re.compile(r"^[A-Za-z0-9_.: @+\-]{1,80}$")
SAFE_TAGS_RE = re.compile(r"^[A-Za-z0-9_,+\-]{1,300}$")
CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


@dataclass(slots=True)
class MaigretRunResult:
    run_id: str
    usernames: list[str]
    return_code: int
    stdout: str
    stderr: str
    reports: list[str]
    parsed_results: dict[str, list[str]]
    parsed_accounts: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    timed_out: bool = False


def default_reports_dir() -> Path:
    return Path(os.environ.get("MAIGRET_MCP_REPORTS_DIR", "/app/reports")).resolve()


@lru_cache(maxsize=1)
def get_max_sites_count() -> int:
    """Resolve the maximum site count from Maigret's db_meta.json when available."""
    candidates: list[Path] = []

    # Prefer the vendored metadata: the Docker build copies it over Maigret's own
    # resources, and the scheduled sync workflow is what keeps it current. Reading
    # it first also makes local runs agree with the image instead of whatever
    # Maigret version happens to be installed in the dev virtualenv.
    repo_root = Path(__file__).resolve().parents[2]
    candidates.append(repo_root / "vendor" / "maigret" / "resources" / "db_meta.json")

    try:
        import maigret  # type: ignore[import-not-found]

        candidates.append(Path(maigret.__file__).resolve().parent / "resources" / "db_meta.json")
    except Exception:
        pass

    for meta_path in candidates:
        if meta_path.is_file():
            try:
                data = json.loads(meta_path.read_text(encoding="utf-8"))
                count = int(data.get("sites_count", 0))
                if count > 0:
                    return count
            except (OSError, ValueError, TypeError):
                continue

    return DEFAULT_MAX_SITES


def validate_username(username: str) -> str:
    username = username.strip()
    if not SAFE_USERNAME_RE.match(username):
        raise ValueError("username must be 1-128 chars and must not contain control characters")
    if username.startswith("-"):
        raise ValueError("username must not start with '-'")
    return username


def validate_usernames(usernames: Iterable[str]) -> list[str]:
    values = [validate_username(u) for u in usernames]
    if not values:
        raise ValueError("at least one username is required")
    if len(values) > 20:
        raise ValueError("at most 20 usernames are allowed per run")
    return values


def validate_tags(tags: str, *, field_name: str = "tags") -> str:
    tags = tags.strip()
    if not SAFE_TAGS_RE.match(tags):
        raise ValueError(f"{field_name} contains unsupported characters")
    parts = [part.strip() for part in tags.split(",")]
    if any(not part or part.startswith("-") for part in parts):
        raise ValueError(f"{field_name} must be a comma-separated list of non-empty tags not starting with '-'")
    return ",".join(parts)


def validate_site(site: str) -> str:
    site = site.strip()
    if not SAFE_SITE_RE.match(site) or site.startswith("-"):
        raise ValueError(f"site contains unsupported characters: {site!r}")
    return site


def validate_proxy(proxy: str) -> str:
    proxy = proxy.strip()
    if CONTROL_CHARS_RE.search(proxy):
        raise ValueError("proxy must not contain control characters")
    if not proxy.startswith(("http://", "https://", "socks4://", "socks5://")):
        raise ValueError("proxy must start with http://, https://, socks4:// or socks5://")
    return proxy


def validate_reports_dir(path: Path | None) -> Path:
    base = default_reports_dir()
    target = (path or base).resolve()
    if target != base and base not in target.parents:
        raise ValueError("reports_dir must be inside the configured reports directory")
    target.mkdir(parents=True, exist_ok=True)
    return target


def create_run_dir(reports_dir: Path) -> tuple[str, Path]:
    """Create an isolated subdirectory for a single Maigret run."""
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    run_id = f"{timestamp}_{uuid.uuid4().hex[:8]}"
    run_dir = (reports_dir / run_id).resolve()
    if reports_dir not in run_dir.parents:
        raise ValueError("failed to create isolated run directory")
    run_dir.mkdir(parents=True, exist_ok=True)
    return run_id, run_dir


def resolve_report_path(report_path: str, reports_dir: Path | None = None) -> Path:
    """Resolve a relative or absolute report path strictly within reports_dir."""
    if not report_path or CONTROL_CHARS_RE.search(report_path):
        raise ValueError("report_path is invalid")

    base = validate_reports_dir(reports_dir)
    candidate = Path(report_path)
    if not candidate.is_absolute():
        candidate = base / candidate

    resolved = candidate.resolve()
    if resolved == base or base not in resolved.parents:
        raise ValueError("report_path must be inside the configured reports directory")
    if resolved.name == ".gitkeep":
        raise ValueError("access to .gitkeep is not allowed")
    return resolved


def build_maigret_command(
    usernames: list[str],
    *,
    report_formats: list[ReportFormat],
    reports_dir: Path,
    top_sites: int = 500,
    all_sites: bool = False,
    timeout: int = 30,
    retries: int = 1,
    tags: str | None = None,
    exclude_tags: str | None = None,
    sites: list[str] | None = None,
    with_domains: bool = False,
    no_recursion: bool = False,
    no_extracting: bool = False,
    print_errors: bool = False,
    proxy: str | None = None,
) -> list[str]:
    max_sites = get_max_sites_count()
    if not 1 <= top_sites <= max_sites:
        raise ValueError(f"top_sites must be between 1 and {max_sites}")
    if not 1 <= timeout <= 180:
        raise ValueError("timeout must be between 1 and 180 seconds")
    if not 0 <= retries <= 5:
        raise ValueError("retries must be between 0 and 5")

    formats = report_formats or ["txt", "html", "json"]
    for fmt in formats:
        if fmt not in REPORT_FORMAT_FLAGS:
            raise ValueError(f"unsupported report format: {fmt}")

    cmd = [sys.executable, "-m", "maigret"]

    if all_sites:
        cmd.append("--all-sites")
    else:
        cmd.extend(["--top-sites", str(top_sites)])

    cmd.extend(["--timeout", str(timeout), "--retries", str(retries)])
    cmd.extend(["--folderoutput", str(reports_dir)])
    cmd.extend(["--no-color", "--no-progressbar"])

    if tags:
        cmd.extend(["--tags", validate_tags(tags, field_name="tags")])

    if exclude_tags:
        cmd.extend(["--exclude-tags", validate_tags(exclude_tags, field_name="exclude_tags")])

    for site in sites or []:
        cmd.extend(["--site", validate_site(site)])

    if with_domains:
        cmd.append("--with-domains")
    if no_recursion:
        cmd.append("--no-recursion")
    if no_extracting:
        cmd.append("--no-extracting")
    if print_errors:
        cmd.append("--print-errors")

    if proxy:
        # Proxy credentials should be passed at runtime only. They are never written to repo files.
        cmd.extend(["--proxy", validate_proxy(proxy)])

    for fmt in formats:
        cmd.extend(REPORT_FORMAT_FLAGS[fmt])

    # Place positional usernames after '--' so arguments can never be parsed as CLI flags.
    cmd.append("--")
    cmd.extend(usernames)

    return cmd


def list_report_files(reports_dir: Path, *, limit: int | None = None) -> list[str]:
    if not reports_dir.exists():
        return []
    files = [
        path
        for path in reports_dir.rglob("*")
        if path.is_file() and path.name != ".gitkeep"
    ]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    if limit is not None and limit > 0:
        files = files[:limit]
    return [str(path) for path in files]


def list_report_entries(reports_dir: Path, *, limit: int = 100) -> list[dict[str, Any]]:
    if not reports_dir.exists():
        return []
    files = [
        path
        for path in reports_dir.rglob("*")
        if path.is_file() and path.name != ".gitkeep"
    ]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    if limit > 0:
        files = files[:limit]
    entries: list[dict[str, Any]] = []
    for path in files:
        stat = path.stat()
        entries.append(
            {
                "path": str(path),
                "relative_path": path.relative_to(reports_dir).as_posix(),
                "size_bytes": stat.st_size,
                "modified_at": datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat(),
            }
        )
    return entries


def parse_txt_reports(run_dir: Path) -> dict[str, list[str]]:
    parsed: dict[str, list[str]] = {}
    for path in sorted(run_dir.glob("report_*.txt")):
        urls: list[str] = []
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if line.startswith(("http://", "https://")):
                urls.append(line)
        parsed[path.stem.removeprefix("report_")] = urls
    return parsed


def parse_json_reports(run_dir: Path) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[str]]]:
    """Parse Maigret simple JSON reports into structured accounts and URL lists."""
    parsed_accounts: dict[str, list[dict[str, Any]]] = {}
    parsed_urls: dict[str, list[str]] = {}

    for path in sorted(run_dir.glob("report_*.json")):
        username_key = path.stem.removeprefix("report_")
        if username_key.endswith("_simple"):
            username_key = username_key.removesuffix("_simple")

        try:
            payload = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, json.JSONDecodeError):
            continue

        if not isinstance(payload, dict):
            continue

        accounts: list[dict[str, Any]] = []
        urls: list[str] = []
        for site_name, entry in payload.items():
            if not isinstance(entry, dict):
                continue
            status_obj = entry.get("status")
            status_str = ""
            tags: list[str] = []
            ids: dict[str, Any] = {}
            if isinstance(status_obj, dict):
                status_str = str(status_obj.get("status", "")).strip()
                raw_tags = status_obj.get("tags")
                if isinstance(raw_tags, list):
                    tags = [str(t) for t in raw_tags]
                raw_ids = status_obj.get("ids")
                if isinstance(raw_ids, dict):
                    ids = raw_ids

            # In simple JSON output, Maigret typically writes claimed accounts; if status is
            # explicitly non-claimed, skip it.
            if status_str and status_str.lower() not in {"claimed", "found", "available_claimed"}:
                continue

            url = entry.get("url_user") or entry.get("url") or ""
            if isinstance(url, str) and url.startswith(("http://", "https://")):
                urls.append(url)

            account_info: dict[str, Any] = {
                "site": str(site_name),
                "url": url,
            }
            if tags:
                account_info["tags"] = tags
            if ids:
                account_info["extracted_ids"] = ids
            accounts.append(account_info)

        parsed_accounts[username_key] = accounts
        parsed_urls[username_key] = urls

    return parsed_accounts, parsed_urls


def _collect_run_outputs(run_dir: Path) -> tuple[list[str], dict[str, list[str]], dict[str, list[dict[str, Any]]]]:
    reports = list_report_files(run_dir)
    parsed_accounts, json_urls = parse_json_reports(run_dir)
    txt_urls = parse_txt_reports(run_dir)

    parsed_results: dict[str, list[str]] = {}
    for key, urls in txt_urls.items():
        parsed_results[key] = urls
    for key, urls in json_urls.items():
        if key not in parsed_results or not parsed_results[key]:
            parsed_results[key] = urls

    return reports, parsed_results, parsed_accounts


def read_report_file(
    report_path: str,
    *,
    reports_dir: Path | None = None,
    max_bytes: int = 200_000,
) -> dict[str, Any]:
    """Safely read a generated report inside reports_dir."""
    if not 1 <= max_bytes <= 2_000_000:
        raise ValueError("max_bytes must be between 1 and 2000000")

    base = validate_reports_dir(reports_dir)
    resolved = resolve_report_path(report_path, reports_dir=base)
    if not resolved.is_file():
        raise FileNotFoundError(f"report not found: {report_path}")

    size_bytes = resolved.stat().st_size
    suffix = resolved.suffix.lower()
    relative_path = resolved.relative_to(base).as_posix()

    if suffix not in TEXT_REPORT_EXTENSIONS:
        return {
            "path": str(resolved),
            "relative_path": relative_path,
            "size_bytes": size_bytes,
            "binary": True,
            "truncated": False,
            "content": None,
            "message": f"Binary report ({suffix or 'unknown'}) cannot be returned as plain text.",
        }

    with resolved.open("rb") as fh:
        raw = fh.read(max_bytes + 1)

    truncated = len(raw) > max_bytes
    if truncated:
        raw = raw[:max_bytes]

    return {
        "path": str(resolved),
        "relative_path": relative_path,
        "size_bytes": size_bytes,
        "binary": False,
        "truncated": truncated,
        "content": raw.decode("utf-8", errors="replace"),
    }


def delete_report_file(report_path: str, *, reports_dir: Path | None = None) -> dict[str, Any]:
    """Safely delete a generated report file and remove its parent run dir if empty."""
    base = validate_reports_dir(reports_dir)
    resolved = resolve_report_path(report_path, reports_dir=base)
    if not resolved.is_file():
        raise FileNotFoundError(f"report not found: {report_path}")

    relative_path = resolved.relative_to(base).as_posix()
    resolved.unlink()

    parent = resolved.parent
    if parent != base and base in parent.parents:
        try:
            parent.rmdir()
        except OSError:
            pass

    return {
        "deleted": True,
        "path": str(resolved),
        "relative_path": relative_path,
    }


def _decode_tail(data: bytes | str | None, limit: int = 12000) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        text = data.decode("utf-8", errors="replace")
    else:
        text = data
    return text[-limit:]


def run_maigret(
    usernames: Iterable[str],
    *,
    report_formats: list[ReportFormat] | None = None,
    reports_dir: Path | None = None,
    process_timeout: int = DEFAULT_PROCESS_TIMEOUT,
    **kwargs: Any,
) -> MaigretRunResult:
    safe_usernames = validate_usernames(usernames)
    safe_reports_dir = validate_reports_dir(reports_dir)
    run_id, run_dir = create_run_dir(safe_reports_dir)

    cmd = build_maigret_command(
        safe_usernames,
        report_formats=report_formats or ["txt", "html", "json"],
        reports_dir=run_dir,
        **kwargs,
    )

    timed_out = False
    try:
        completed = subprocess.run(
            cmd,
            cwd=str(run_dir),
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=process_timeout,
            check=False,
        )
        return_code = completed.returncode
        stdout_tail = _decode_tail(completed.stdout)
        stderr_tail = _decode_tail(completed.stderr)
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        return_code = -1
        stdout_tail = _decode_tail(exc.stdout)
        stderr_tail = _decode_tail(exc.stderr) or f"Maigret timed out after {process_timeout} seconds"

    reports, parsed_results, parsed_accounts = _collect_run_outputs(run_dir)

    return MaigretRunResult(
        run_id=run_id,
        usernames=safe_usernames,
        return_code=return_code,
        stdout=stdout_tail,
        stderr=stderr_tail,
        reports=reports,
        parsed_results=parsed_results,
        parsed_accounts=parsed_accounts,
        timed_out=timed_out,
    )


async def run_maigret_async(
    usernames: Iterable[str],
    *,
    report_formats: list[ReportFormat] | None = None,
    reports_dir: Path | None = None,
    process_timeout: int = DEFAULT_PROCESS_TIMEOUT,
    **kwargs: Any,
) -> MaigretRunResult:
    """Async version of run_maigret with graceful timeout handling."""
    safe_usernames = validate_usernames(usernames)
    safe_reports_dir = validate_reports_dir(reports_dir)
    run_id, run_dir = create_run_dir(safe_reports_dir)

    cmd = build_maigret_command(
        safe_usernames,
        report_formats=report_formats or ["txt", "html", "json"],
        reports_dir=run_dir,
        **kwargs,
    )

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(run_dir),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    timed_out = False
    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            proc.communicate(),
            timeout=process_timeout,
        )
        return_code = proc.returncode if proc.returncode is not None else -1
    except asyncio.TimeoutError:
        timed_out = True
        proc.terminate()
        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=5)
        except asyncio.TimeoutError:
            proc.kill()
            stdout_bytes, stderr_bytes = await proc.communicate()
        return_code = -1

    stdout_tail = _decode_tail(stdout_bytes)
    stderr_tail = _decode_tail(stderr_bytes)
    if timed_out and not stderr_tail:
        stderr_tail = f"Maigret timed out after {process_timeout} seconds"

    reports, parsed_results, parsed_accounts = _collect_run_outputs(run_dir)

    return MaigretRunResult(
        run_id=run_id,
        usernames=safe_usernames,
        return_code=return_code,
        stdout=stdout_tail,
        stderr=stderr_tail,
        reports=reports,
        parsed_results=parsed_results,
        parsed_accounts=parsed_accounts,
        timed_out=timed_out,
    )


def run_stats(process_timeout: int = 120) -> dict[str, str | int | bool]:
    try:
        completed = subprocess.run(
            [sys.executable, "-m", "maigret", "--stats", "--no-color"],
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=process_timeout,
            check=False,
        )
        return {
            "return_code": completed.returncode,
            "timed_out": False,
            "stdout": _decode_tail(completed.stdout),
            "stderr": _decode_tail(completed.stderr),
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "return_code": -1,
            "timed_out": True,
            "stdout": _decode_tail(exc.stdout),
            "stderr": _decode_tail(exc.stderr) or f"Maigret stats timed out after {process_timeout} seconds",
        }


async def run_stats_async(process_timeout: int = 120) -> dict[str, str | int | bool]:
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "maigret",
        "--stats",
        "--no-color",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=process_timeout)
        return {
            "return_code": proc.returncode if proc.returncode is not None else -1,
            "timed_out": False,
            "stdout": _decode_tail(stdout_bytes),
            "stderr": _decode_tail(stderr_bytes),
        }
    except asyncio.TimeoutError:
        proc.terminate()
        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=5)
        except asyncio.TimeoutError:
            proc.kill()
            stdout_bytes, stderr_bytes = await proc.communicate()
        return {
            "return_code": -1,
            "timed_out": True,
            "stdout": _decode_tail(stdout_bytes),
            "stderr": _decode_tail(stderr_bytes) or f"Maigret stats timed out after {process_timeout} seconds",
        }