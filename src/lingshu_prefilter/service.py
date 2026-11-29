"""事件预筛服务：订阅身体事件 → 规则引擎 → 经 MCP 调 Hub 的 child.record / notify。"""

from __future__ import annotations

import asyncio
import json
import logging
from urllib.parse import urlparse

import aiomqtt
import httpx

from .rules import Action, NotifyAction, RecordAction, RuleEngine
from .settings import Settings

log = logging.getLogger(__name__)


def parse_mqtt(url: str) -> tuple[str, int]:
    p = urlparse(url)
    return p.hostname or "localhost", p.port or 1883


class Prefilter:
    def __init__(self, settings: Settings):
        self._settings = settings
        self._bodies = {b.strip() for b in settings.bodies.split(",") if b.strip()}
        self._notify_members = [m.strip() for m in settings.notify_members.split(",") if m.strip()]
        self._engine = RuleEngine(
            child_id=settings.child_id,
            notify_members=self._notify_members,
            cry_sustain_count=settings.cry_sustain_count,
            cry_sustain_window_s=settings.cry_sustain_window_s,
            notify_cooldown_s=settings.notify_cooldown_s,
        )
        self._http = httpx.AsyncClient(timeout=10.0, trust_env=False)

    async def run(self) -> None:
        host, port = parse_mqtt(self._settings.mqtt_url)
        while True:
            try:
                async with aiomqtt.Client(hostname=host, port=port) as client:
                    if self._bodies:
                        for b in self._bodies:
                            await client.subscribe(f"lingshu/body/{b}/event", qos=1)
                    else:
                        await client.subscribe("lingshu/body/+/event", qos=1)
                    log.info("事件预筛在线：订阅身体 %s", ",".join(sorted(self._bodies)) or "+")
                    async for message in client.messages:
                        await self._on_message(message.topic.value, message.payload.decode(errors="replace"))
            except aiomqtt.MqttError as e:
                log.warning("MQTT 断开，5 秒后重连：%s", e)
                await asyncio.sleep(5)

    async def _on_message(self, topic: str, raw: str) -> None:
        parts = topic.split("/")
        body_id = parts[2] if len(parts) >= 3 else "?"
        try:
            event = json.loads(raw)
        except ValueError:
            log.warning("无法解析事件（%s）：%s", body_id, raw[:200])
            return
        for action in self._engine.handle(body_id, event):
            await self._dispatch(action)

    async def _dispatch(self, action: Action) -> None:
        if isinstance(action, RecordAction):
            await self._call_tool(
                "child_record",
                {"child_id": action.child_id, "kind": action.kind, "note": action.note, "meta": action.meta},
            )
        elif isinstance(action, NotifyAction):
            await self._call_tool(
                "notify", {"member": action.member, "text": action.text, "kind": action.kind, "title": action.title}
            )

    async def _call_tool(self, name: str, arguments: dict) -> None:
        if not self._settings.hub_url:
            log.info("dry-run 工具 %s：%s", name, json.dumps(arguments, ensure_ascii=False))
            return
        token = self._settings.hub_token.get_secret_value() if self._settings.hub_token else ""
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        try:
            r = await self._http.post(self._settings.hub_url.rstrip("/") + "/mcp", headers=headers, json=body)
            r.raise_for_status()
            data = r.json()
            result = data.get("result") or {}
            if result.get("isError"):
                text = (result.get("content") or [{}])[0].get("text", "")
                log.warning("Hub 拒绝工具 %s：%s", name, text[:200])
            else:
                log.info("已执行 %s", name)
        except (httpx.HTTPError, ValueError) as e:
            log.warning("调用 Hub 失败（%s）：%s", name, e)

    async def aclose(self) -> None:
        await self._http.aclose()
