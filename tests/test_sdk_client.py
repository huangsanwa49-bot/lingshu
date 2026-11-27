"""用 MCP Python SDK 客户端经真实 HTTP 调 Hub，模拟 Hermes 的 mcp_servers.<name>.headers 配置。"""

from __future__ import annotations

import asyncio
import json

import httpx2
import pytest
import uvicorn
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from xiaojia_hub.app import create_app
from xiaojia_hub.ha import FakeHomeAssistant
from xiaojia_hub.settings import Settings

from .conftest import BODIES_FILE, POLICY_FILE

pytestmark = pytest.mark.db


async def test_sdk_client_over_http(pg: dict[str, str]) -> None:
    settings = Settings(database_url=pg["app_url"], policy_file=POLICY_FILE, bodies_file=BODIES_FILE)  # type: ignore[arg-type]
    ha = FakeHomeAssistant()
    app = create_app(settings, ha=ha)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    serve_task = asyncio.create_task(server.serve())
    try:
        while not server.started:
            assert not serve_task.done(), "uvicorn 启动失败"
            await asyncio.sleep(0.05)
        port = server.servers[0].sockets[0].getsockname()[1]
        _, token = await app.state.hub.tokens.create("admin", note="sdk-test")

        # trust_env=False：开发机开着系统代理时，发往 127.0.0.1 的请求也会被交给代理
        http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, trust_env=False)
        async with http, Client(streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=http)) as client:
            names = {t.name for t in (await client.list_tools()).tools}
            assert "ha_light_turn_on" in names
            result = await client.call_tool("ha_light_turn_on", {"entity_id": "light.bedroom"})
            assert not result.is_error
            assert json.loads(result.content[0].text)["state"] == "on"
        assert ha.calls[-1] == ("light", "turn_on", {"entity_id": "light.bedroom"})
    finally:
        server.should_exit = True
        await serve_task
