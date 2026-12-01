"""Unit tests for SecurityAndHealthMiddleware."""

from __future__ import annotations

import asyncio
import json
import unittest

from maigret_mcp.middleware import SecurityAndHealthMiddleware


async def _call_asgi(app, *, method: str = "GET", path: str = "/", headers: list[tuple[bytes, bytes]] | None = None):
    messages: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        messages.append(message)

    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "headers": headers or [],
    }
    await app(scope, receive, send)
    start = next(m for m in messages if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
    return start["status"], dict(start.get("headers", [])), body


async def _dummy_app(scope, receive, send):
    body = b'{"ok":true}'
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-type", b"application/json")],
        }
    )
    await send({"type": "http.response.body", "body": body})


class MiddlewareTests(unittest.TestCase):
    def test_healthz_bypasses_auth(self) -> None:
        app = SecurityAndHealthMiddleware(_dummy_app, auth_token="secret-token")
        status, _, body = asyncio.run(_call_asgi(app, method="GET", path="/healthz"))
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["status"], "ok")

    def test_rejects_missing_or_wrong_token(self) -> None:
        app = SecurityAndHealthMiddleware(_dummy_app, auth_token="secret-token")
        status_missing, _, _ = asyncio.run(_call_asgi(app, method="POST", path="/mcp"))
        self.assertEqual(status_missing, 401)

        status_wrong, _, _ = asyncio.run(
            _call_asgi(
                app,
                method="POST",
                path="/mcp",
                headers=[(b"authorization", b"Bearer wrong-token")],
            )
        )
        self.assertEqual(status_wrong, 401)

    def test_allows_valid_bearer_token(self) -> None:
        app = SecurityAndHealthMiddleware(_dummy_app, auth_token="secret-token")
        status, _, body = asyncio.run(
            _call_asgi(
                app,
                method="POST",
                path="/mcp",
                headers=[(b"authorization", b"Bearer secret-token")],
            )
        )
        self.assertEqual(status, 200)
        self.assertEqual(body, b'{"ok":true}')

    def test_allows_all_when_auth_disabled(self) -> None:
        app = SecurityAndHealthMiddleware(_dummy_app, auth_token=None)
        status, _, _ = asyncio.run(_call_asgi(app, method="POST", path="/mcp"))
        self.assertEqual(status, 200)


if __name__ == "__main__":
    unittest.main()