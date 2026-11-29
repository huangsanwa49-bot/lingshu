"""Hub 提供的工具。工具名用点分（与权限配置一致），对 MCP 暴露时把点换成下划线，
因为部分模型接口的函数名不允许点号。

工具参数模型一律 extra="forbid"：不接受参数里自报的成员、可信度等字段。
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import Field, StringConstraints

from .errors import ToolError
from .toolspec import ToolContext, ToolSpec, _Args


def _entity(domain: str) -> Any:
    return Annotated[str, StringConstraints(pattern=rf"^{domain}\.[a-z0-9_]+$")]


def _summary(state: dict[str, Any]) -> dict[str, Any]:
    """只返回必要字段：工具结果会随对话发往云端模型（方案 7.3）。"""
    attrs = state.get("attributes", {})
    out = {"entity_id": state["entity_id"], "name": attrs.get("friendly_name"), "state": state["state"]}
    if "unit_of_measurement" in attrs:
        out["unit"] = attrs["unit_of_measurement"]
    return out


# ---- demo ----


class EchoArgs(_Args):
    text: str = Field(max_length=500)


async def _echo(ctx: ToolContext, a: EchoArgs) -> Any:
    return {"echo": a.text, "profile": ctx.identity.profile}


# ---- 灯 ----


class NoArgs(_Args):
    pass


class LightOnArgs(_Args):
    entity_id: _entity("light")  # type: ignore[valid-type]
    brightness_pct: int | None = Field(default=None, ge=1, le=100)


class LightOffArgs(_Args):
    entity_id: _entity("light")  # type: ignore[valid-type]


async def _light_list(ctx: ToolContext, a: NoArgs) -> Any:
    return [_summary(s) for s in await ctx.ha.list_states("light")]


async def _light_on(ctx: ToolContext, a: LightOnArgs) -> Any:
    data: dict[str, Any] = {"entity_id": a.entity_id}
    if a.brightness_pct is not None:
        data["brightness_pct"] = a.brightness_pct
    await ctx.ha.call_service("light", "turn_on", data)
    return _summary(await ctx.ha.get_state(a.entity_id))


async def _light_off(ctx: ToolContext, a: LightOffArgs) -> Any:
    await ctx.ha.call_service("light", "turn_off", {"entity_id": a.entity_id})
    return _summary(await ctx.ha.get_state(a.entity_id))


# ---- 传感器 ----


class SensorArgs(_Args):
    entity_id: _entity("sensor")  # type: ignore[valid-type]


async def _sensor_read(ctx: ToolContext, a: SensorArgs) -> Any:
    return _summary(await ctx.ha.get_state(a.entity_id))


# ---- 门锁（R3） ----


class LockArgs(_Args):
    entity_id: _entity("lock")  # type: ignore[valid-type]


async def _lock(ctx: ToolContext, a: LockArgs) -> Any:
    await ctx.ha.call_service("lock", "lock", {"entity_id": a.entity_id})
    return _summary(await ctx.ha.get_state(a.entity_id))


async def _unlock(ctx: ToolContext, a: LockArgs) -> Any:
    await ctx.ha.call_service("lock", "unlock", {"entity_id": a.entity_id})
    return _summary(await ctx.ha.get_state(a.entity_id))


# ---- 通知 ----

_NOTIFY_KINDS = Literal["info", "task", "approval", "alert"]


class NotifyArgs(_Args):
    member: str = Field(max_length=64)
    text: str = Field(max_length=2000)
    kind: _NOTIFY_KINDS = "info"
    title: str | None = Field(default=None, max_length=200)


async def _notify(ctx: ToolContext, a: NotifyArgs) -> Any:
    if ctx.config is None or ctx.notifier is None:
        raise ToolError("通知子系统未装配")
    if a.member not in ctx.config.policy.members:
        raise ToolError(f"成员 {a.member} 不存在")
    await ctx.notifier.notify(a.member, a.text, kind=a.kind, title=a.title)
    return {"member": a.member, "kind": a.kind, "sent": True}


TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec("demo.echo", "联调用的假工具：原样返回文本。", EchoArgs, _echo),
    ToolSpec("ha.light.list", "列出家里的灯及其开关状态。", NoArgs, _light_list),
    ToolSpec("ha.light.turn_on", "打开一盏灯，可选亮度百分比。", LightOnArgs, _light_on),
    ToolSpec("ha.light.turn_off", "关闭一盏灯。", LightOffArgs, _light_off),
    ToolSpec("ha.sensor.read", "读取一个传感器（温度、湿度等）的当前值。", SensorArgs, _sensor_read),
    ToolSpec("ha.lock.lock", "锁上门锁（安全方向，不需要确认）。", LockArgs, _lock),
    ToolSpec("ha.lock.unlock", "打开门锁（高风险操作，需本人确认）。", LockArgs, _unlock),
    ToolSpec("notify", "给一位家庭成员发通知（写进收件箱，App 播报）。", NotifyArgs, _notify),
)


def build_registry(tools: tuple[ToolSpec, ...] | None = None) -> dict[str, ToolSpec]:
    if tools is None:
        tools = TOOLS
    reg: dict[str, ToolSpec] = {}
    for t in tools:
        if t.mcp_name in reg:
            raise ValueError(f"工具名冲突：{t.mcp_name}")
        reg[t.mcp_name] = t
    return reg


# 身体与育儿工具分别定义在 body.py / child.py（依赖 toolspec 的原语），
# 在末尾导入并并入默认工具表。
from .body import BODY_TOOLS  # noqa: E402
from .child import CHILD_TOOLS  # noqa: E402

TOOLS = TOOLS + BODY_TOOLS + CHILD_TOOLS
