"""Lightweight ASGI middleware for health checks and optional Bearer authentication."""

from __future__ import annotations

import hmac
import json
from typing import Any, Awaitable, Callable

from . import __version__

ASGIReceive = Callable[[], Awaitable[dict[str, Any]]]
ASGISend = Callable[[dict[str, Any]], Awaitable[None]]
ASGIApp = Callable[[dict[str, Any], ASGIReceive, ASGISend], Awaitable[None]]


class SecurityAndHealthMiddleware:
    """ASGI wrapper adding /healthz and optional Bearer token authentication."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        auth_token: str | None = None,
        health_path: str = "/healthz",
    ) -> None:
        self.app = app
        self.auth_token = (auth_token or "").strip() or None
        self.health_path = health_path

    async def __call__(self, scope: dict[str, Any], receive: ASGIReceive, send: ASGISend) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        method = str(scope.get("method", "GET")).upper()

        if path == self.health_path and method in {"GET", "HEAD"}:
            body = (
                b""
                if method == "HEAD"
                else json.dumps({"status": "ok", "version": __version__}).encode("utf-8")
            )
            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [
                        (b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode("ascii")),
                    ],
                }
            )
            await send({"type": "http.response.body", "body": body})
            return

        if self.auth_token is not None:
            auth_header = ""
            for raw_name, raw_value in scope.get("headers", []):
                if raw_name.lower() == b"authorization":
                    auth_header = raw_value.decode("latin-1").strip()
                    break

            expected = f"Bearer {self.auth_token}"
            if not hmac.compare_digest(auth_header, expected):
                body = json.dumps({"error": "unauthorized"}).encode("utf-8")
                await send(
                    {
                        "type": "http.response.start",
                        "status": 401,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"www-authenticate", b"Bearer"),
                            (b"content-length", str(len(body)).encode("ascii")),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": body})
                return

        await self.app(scope, receive, send)