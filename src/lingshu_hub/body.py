"""身体（智能体分身）的命令面与 MQTT 桥。

Hermes 不直接对婴儿说话：它调 body.* 工具，由 Hub 把意图翻译成身体能执行的指令，
经 MQTT 下发给本体（如 nursery-01）。安抚类反射（哭→摇篮曲）在本体本地执行，不经过这里。

消息契约见 robot/docs/mqtt-contract.md；本文件里的主题与信封结构须与它保持一致。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Protocol

from typing import Annotated

from pydantic import Field, StringConstraints

from .config import Body, HubConfig
from .content import Catalog
from .errors import ToolError
from .toolspec import ToolContext, ToolSpec, _Args

log = logging.getLogger(__name__)

CMD_TOPIC = "lingshu/body/{body_id}/cmd"
EVENT_TOPIC = "lingshu/body/{body_id}/event"
STATE_TOPIC = "lingshu/body/{body_id}/state"

VOLUME_DEFAULT_PCT = 40
# Hub 侧第一道音量闸：本体的固件另有 dBSPL 硬上限，这里不替代它，只是兜底。
VOLUME_CEILING_PCT = 60


class BodyBridge(Protocol):
    """把指令发给身体。实现：NullBodyBridge（无 MQTT）或 MqttBodyBridge。"""

    kind: str

    async def publish(self, body_id: str, type: str, payload: dict[str, Any]) -> None: ...
    async def aclose(self) -> None: ...


class NullBodyBridge:
    """未配置 MQTT 时的占位实现：只记录指令，便于测试与演示。"""

    kind = "null"

    def __init__(self) -> None:
        self.published: list[tuple[str, str, dict[str, Any]]] = []

    async def publish(self, body_id: str, type: str, payload: dict[str, Any]) -> None:
        self.published.append((body_id, type, payload))

    async def aclose(self) -> None:
        pass


def _envelope(type: str, payload: dict[str, Any]) -> dict[str, Any]:
    return {"id": str(uuid.uuid4()), "ts": datetime.now(timezone.utc).isoformat(), "type": type, "payload": payload}


class MqttBodyBridge:
    """经 MQTT 下发指令；连接中断自动重连。回传默认只记日志（事件预筛在 P2 接上）。"""

    kind = "mqtt"

    def __init__(
        self,
        host: str,
        port: int,
        *,
        username: str | None = None,
        password: str | None = None,
        on_message: Any = None,
        max_queue: int = 1000,
    ) -> None:
        self._host, self._port = host, port
        self._username, self._password = username, password
        self._on_message = on_message
        # 有界队列：MQTT 断连时指令会积压，满了就拒绝入队（工具返回 error），
        # 而不是无限增长、还向调用方报「播放成功」。
        self._queue: asyncio.Queue[tuple[str, str, dict[str, Any]]] = asyncio.Queue(maxsize=max_queue)
        self._task: asyncio.Task[None] | None = None
        self._closed = False

    async def publish(self, body_id: str, type: str, payload: dict[str, Any]) -> None:
        try:
            self._queue.put_nowait((body_id, type, payload))
        except asyncio.QueueFull as e:
            raise ToolError("身体指令队列已满（MQTT 未连接或积压），本次指令未送达") from e

    @classmethod
    def from_url(cls, url: str, *, username: str | None = None, password: str | None = None) -> MqttBodyBridge:
        """从 mqtt://[user:pass@]host[:port] 解析。TLS（mqtts://）随 Mosquitto 部署在 P2 接入。"""
        from urllib.parse import urlparse

        p = urlparse(url)
        if p.scheme != "mqtt":
            raise ValueError(f"P0 只支持 mqtt:// 明文地址（TLS 在 P2 接入）：{url}")
        host = p.hostname
        if not host:
            raise ValueError(f"MQTT 地址缺少主机名：{url}")
        return cls(host, p.port or 1883, username=p.username or username, password=p.password or password)

    async def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="mqtt-body-bridge")

    async def _run(self) -> None:
        import aiomqtt  # 延迟导入：无 MQTT 的环境不影响 Hub 启动

        while not self._closed:
            try:
                async with aiomqtt.Client(
                    hostname=self._host, port=self._port, username=self._username, password=self._password
                ) as client:
                    await client.subscribe(EVENT_TOPIC.format(body_id="+"))
                    await client.subscribe(STATE_TOPIC.format(body_id="+"))
                    log.info("MQTT 已连接（%s:%s）", self._host, self._port)
                    await self._serve(client)
            except aiomqtt.MqttError as e:
                if self._closed:
                    return
                log.warning("MQTT 断开，5 秒后重连：%s", e)
                await asyncio.sleep(5)

    async def _serve(self, client: Any) -> None:
        while not self._closed:
            while True:
                try:
                    body_id, type_, payload = self._queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                msg = _envelope(type_, payload)
                await client.publish(
                    CMD_TOPIC.format(body_id=body_id), json.dumps(msg, ensure_ascii=False), qos=1
                )
            try:
                message = await asyncio.wait_for(anext(client.messages), timeout=0.5)
            except (StopAsyncIteration, asyncio.TimeoutError):
                continue
            topic = message.topic.value if hasattr(message.topic, "value") else str(message.topic)
            text = message.payload.decode(errors="replace")
            try:
                if self._on_message is not None:
                    await self._on_message(topic, text)
                else:
                    log.info("身体回传 %s：%s", topic, text[:500])
            except Exception:
                log.exception("处理身体回传失败")

    async def aclose(self) -> None:
        self._closed = True
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task


class BodyController:
    """身体指令入口：校验身体与内容，再经桥下发。"""

    def __init__(self, config: HubConfig, catalog: Catalog, bridge: BodyBridge):
        self._config = config
        self._catalog = catalog
        self._bridge = bridge

    @property
    def bridge(self) -> BodyBridge:
        return self._bridge

    def body(self, body_id: str) -> Body:
        body = self._config.bodies.bodies.get(body_id)
        if body is None:
            raise ToolError(f"身体 {body_id} 未登记")
        return body

    def track(self, track_id: str):
        track = self._catalog.tracks.get(track_id)
        if track is None:
            raise ToolError(f"内容 {track_id} 不在目录里")
        return track

    def program(self, program_id: str):
        program = self._catalog.programs.get(program_id)
        if program is None:
            raise ToolError(f"节目 {program_id} 不在目录里")
        return program

    def list_tracks(self, kind: str | None = None) -> list[dict[str, Any]]:
        tracks = self._catalog.tracks.values()
        if kind:
            tracks = [t for t in tracks if t.kind == kind]
        return [t.model_dump(mode="json") for t in tracks]

    def list_programs(self) -> list[dict[str, Any]]:
        return [p.model_dump(mode="json") for p in self._catalog.programs.values()]

    async def publish(self, body_id: str, type_: str, payload: dict[str, Any]) -> None:
        await self._bridge.publish(body_id, type_, payload)


def _clamp_volume(volume_pct: int | None) -> int:
    v = VOLUME_DEFAULT_PCT if volume_pct is None else volume_pct
    return max(1, min(v, VOLUME_CEILING_PCT))


def _require_capability(body: Body, capability: str) -> None:
    if capability not in body.capabilities:
        raise ToolError(f"身体 {body.name} 不具备能力 {capability}")


def _require_can_command(identity: Any, body: Body) -> None:
    """权限引擎已经按工具名把关；这里再核对身体的服务范围（admin 可命令任意身体）。"""
    if identity.system_role is not None:
        return
    if identity.member is None:
        raise ToolError("没有可用的成员身份")
    if identity.role == "admin" or identity.member in body.serves:
        return
    raise ToolError(f"身体 {body.name} 不服务成员 {identity.member}")


def _check_age(body: Body, age_min_months: int, what: str) -> None:
    """身体登记了孩子月龄时，拒绝超过该月龄的内容；未登记（None）则不过滤。"""
    if body.child_age_months is not None and age_min_months > body.child_age_months:
        raise ToolError(f"{what}适合 {age_min_months} 月龄以上，当前孩子的月龄（{body.child_age_months}）未到")


def _ctl(ctx: ToolContext) -> BodyController:
    if ctx.body is None:
        raise ToolError("身体子系统未装配")
    return ctx.body


# ---- 工具参数 ----

def _body_id() -> Any:
    return Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")]


class ListTracksArgs(_Args):
    kind: str | None = Field(default=None, max_length=32)


class ListProgramsArgs(_Args):
    pass


class PlayTrackArgs(_Args):
    body_id: _body_id()
    track_id: str
    volume_pct: int | None = Field(default=None, ge=1, le=100)


class PlayProgramArgs(_Args):
    body_id: _body_id()
    program_id: str
    volume_pct: int | None = Field(default=None, ge=1, le=100)


class StopArgs(_Args):
    body_id: _body_id()


class WhiteNoiseArgs(_Args):
    body_id: _body_id()
    on: bool
    volume_pct: int | None = Field(default=None, ge=1, le=100)


# ---- 工具处理 ----

async def _list_tracks(ctx: ToolContext, a: ListTracksArgs) -> Any:
    return {"tracks": _ctl(ctx).list_tracks(a.kind)}


async def _list_programs(ctx: ToolContext, a: ListProgramsArgs) -> Any:
    return {"programs": _ctl(ctx).list_programs()}


async def _play_track(ctx: ToolContext, a: PlayTrackArgs) -> Any:
    ctl = _ctl(ctx)
    body = ctl.body(a.body_id)
    _require_can_command(ctx.identity, body)
    _require_capability(body, "play_audio")
    track = ctl.track(a.track_id)
    _check_age(body, track.age_min_months, f"曲目 {track.title}")
    payload = {"track_id": track.id, "kind": track.kind, "file": track.file, "volume_pct": _clamp_volume(a.volume_pct)}
    await ctl.publish(a.body_id, "play_track", payload)
    return {"body_id": a.body_id, "type": "play_track", "track_id": track.id, "title": track.title}


async def _play_program(ctx: ToolContext, a: PlayProgramArgs) -> Any:
    ctl = _ctl(ctx)
    body = ctl.body(a.body_id)
    _require_can_command(ctx.identity, body)
    _require_capability(body, "play_audio")
    program = ctl.program(a.program_id)
    _check_age(body, program.age_min_months, f"节目 {program.name}")
    tracks = []
    for i in program.tracks:
        tr = ctl.track(i)
        _check_age(body, tr.age_min_months, f"曲目 {tr.title}")
        tracks.append({"track_id": tr.id, "kind": tr.kind, "file": tr.file})
    payload = {"program_id": program.id, "tracks": tracks, "volume_pct": _clamp_volume(a.volume_pct)}
    await ctl.publish(a.body_id, "play_program", payload)
    return {"body_id": a.body_id, "type": "play_program", "program_id": program.id, "n_tracks": len(tracks)}


async def _stop(ctx: ToolContext, a: StopArgs) -> Any:
    ctl = _ctl(ctx)
    body = ctl.body(a.body_id)
    _require_can_command(ctx.identity, body)
    _require_capability(body, "play_audio")
    await ctl.publish(a.body_id, "stop", {})
    return {"body_id": a.body_id, "type": "stop"}


async def _white_noise(ctx: ToolContext, a: WhiteNoiseArgs) -> Any:
    ctl = _ctl(ctx)
    body = ctl.body(a.body_id)
    _require_can_command(ctx.identity, body)
    _require_capability(body, "white_noise")
    payload = {"on": a.on}
    if a.on:
        payload["volume_pct"] = _clamp_volume(a.volume_pct)
    await ctl.publish(a.body_id, "white_noise", payload)
    return {"body_id": a.body_id, "type": "white_noise", "on": a.on}


BODY_TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec("body.list_tracks", "列出启蒙内容目录里的曲目（儿歌/诗歌/英语/白噪音等），可按类型筛选。", ListTracksArgs, _list_tracks),
    ToolSpec("body.list_programs", "列出内容节目（歌单，如哄睡、晨间玩耍、俯卧练习）。", ListProgramsArgs, _list_programs),
    ToolSpec("body.play_track", "在指定身体上播放一首曲目。", PlayTrackArgs, _play_track),
    ToolSpec("body.play_program", "在指定身体上播放一个节目（歌单）。", PlayProgramArgs, _play_program),
    ToolSpec("body.stop", "停止指定身体的播放。", StopArgs, _stop),
    ToolSpec("body.white_noise", "在指定身体上开启/关闭白噪音。", WhiteNoiseArgs, _white_noise),
)
