"""HTTP 辅助与 MCP 入口的单元测试（不需要数据库）。"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI
from starlette.responses import PlainTextResponse
from starlette.testclient import TestClient

from lingshu_hub import app as hub_app
from lingshu_hub.policy import Identity
from lingshu_hub.web import bearer


def test_bearer_parsing() -> None:
    assert bearer({"authorization": "Bearer abc"}) == "abc"
    assert bearer({"authorization": "bEaReR  abc  "}) == "abc"
    assert bearer({"authorization": "Basic abc"}) is None
    assert bearer({}) is None


class _StubHub:
    def __init__(self) -> None:
        self.audits: list[dict[str, Any]] = []

    async def authenticate(self, token: str | None) -> Identity | None:
        if token == "good":
            return Identity("admin", "admin", "admin", "L3")
        return None

    async def audit_auth_failure(self, reason: str, **kwargs: Any) -> None:
        self.audits.append(kwargs)


def _client() -> tuple[TestClient, _StubHub]:
    async def inner(scope: Any, receive: Any, send: Any) -> None:
        await PlainTextResponse("ok")(scope, receive, send)

    fastapi_app = FastAPI()
    hub = _StubHub()
    fastapi_app.state.hub = hub
    return TestClient(hub_app.BearerAuthMiddleware(inner, fastapi_app)), hub


def test_unknown_path_is_404_without_audit() -> None:
    client, hub = _client()
    assert client.get("/not-a-route").status_code == 404
    assert hub.audits == []


def test_mcp_requires_valid_token_and_audits_failure() -> None:
    client, hub = _client()
    assert client.post("/mcp", content=b"{}").status_code == 401
    assert len(hub.audits) == 1
    assert client.post("/mcp", content=b"{}", headers={"Authorization": "Bearer good"}).status_code == 200
