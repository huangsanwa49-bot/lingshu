"""Hub 提供的工具。工具名用点分（与权限配置一致），对 MCP 暴露时把点换成下划线，
因为部分模型接口的函数名不允许点号。

工具参数模型一律 extra="forbid"：不接受参数里自报的成员、可信度等字段。
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from .ha import HomeAssistant
from .policy import APPROVAL_TOOL, Identity

ConfirmFn = Callable[[Identity, uuid.UUID, uuid.UUID], Awaitable[Any]]


@dataclass(frozen=True)
class ToolContext:
    identity: Identity
    request_id: uuid.UUID
    ha: HomeAssistant
    # 由执行层注入，避免工具直接依赖 Hub 这个组合根
    confirm: ConfirmFn


Handler = Callable[[ToolContext, Any], Awaitable[Any]]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    args_model: type[BaseModel]
    handler: Handler

    @property
    def mcp_name(self) -> str:
        return self.name.replace(".", "_")

    def input_schema(self) -> dict[str, Any]:
        return self.args_model.model_json_schema()


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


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


# ---- R3 确认 ----


class ConfirmArgs(_Args):
    approval_id: uuid.UUID


async def _confirm(ctx: ToolContext, a: ConfirmArgs) -> Any:
    return await ctx.confirm(ctx.identity, a.approval_id, ctx.request_id)


TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec("demo.echo", "联调用的假工具：原样返回文本。", EchoArgs, _echo),
    ToolSpec("ha.light.list", "列出家里的灯及其开关状态。", NoArgs, _light_list),
    ToolSpec("ha.light.turn_on", "打开一盏灯，可选亮度百分比。", LightOnArgs, _light_on),
    ToolSpec("ha.light.turn_off", "关闭一盏灯。", LightOffArgs, _light_off),
    ToolSpec("ha.sensor.read", "读取一个传感器（温度、湿度等）的当前值。", SensorArgs, _sensor_read),
    ToolSpec("ha.lock.lock", "锁上门锁（高风险操作）。", LockArgs, _lock),
    ToolSpec("ha.lock.unlock", "打开门锁（高风险操作，需本人确认）。", LockArgs, _unlock),
    ToolSpec(
        APPROVAL_TOOL,
        "本人确认放行一条由语音发起的高风险操作（待确认项 ID 来自手机通知）。",
        ConfirmArgs,
        _confirm,
    ),
)


def build_registry(tools: tuple[ToolSpec, ...] = TOOLS) -> dict[str, ToolSpec]:
    reg: dict[str, ToolSpec] = {}
    for t in tools:
        if t.mcp_name in reg:
            raise ValueError(f"工具名冲突：{t.mcp_name}")
        reg[t.mcp_name] = t
    return reg
