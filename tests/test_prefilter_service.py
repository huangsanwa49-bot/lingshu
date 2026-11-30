"""事件预筛服务的传输与重试逻辑（不连真实 MQTT / Hub）。"""

from __future__ import annotations

import httpx

from lingshu_prefilter.service import Prefilter, parse_mqtt
from lingshu_prefilter.settings import Settings


def test_parse_mqtt_extracts_credentials() -> None:
    assert parse_mqtt("mqtt://user:pass@h:1883") == ("h", 1883, "user", "pass")
    assert parse_mqtt("mqtt://localhost") == ("localhost", 1883, None, None)


def _prefilter(handler) -> Prefilter:
    s = Settings(hub_url="http://hub.test", hub_token="tok", hub_retries=1, hub_retry_delay_s=0)  # type: ignore[arg-type]
    p = Prefilter(s)
    p._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return p


async def test_call_tool_retries_transient_then_succeeds() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectError("boom")
        return httpx.Response(200, json={"result": {"isError": False, "content": [{"type": "text", "text": "{}"}]}})

    p = _prefilter(handler)
    await p._call_tool("child_record", {"child_id": "baby", "kind": "cry"})
    assert len(calls) == 2
    await p.aclose()


async def test_call_tool_retries_5xx() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(500)
        return httpx.Response(200, json={"result": {"isError": False, "content": [{"type": "text", "text": "{}"}]}})

    p = _prefilter(handler)
    await p._call_tool("child_record", {"child_id": "baby", "kind": "cry"})
    assert len(calls) == 2
    await p.aclose()


async def test_call_tool_does_not_retry_4xx() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(403, json={"detail": "forbidden"})

    p = _prefilter(handler)
    await p._call_tool("notify", {"member": "admin", "text": "x"})
    assert len(calls) == 1
    await p.aclose()
