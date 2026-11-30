"""工具定义原语：ToolContext / ToolSpec / _Args。

工具处理函数、参数模型、权限引擎都依赖这些类型。单独成模块，
避免 tools.py（核心工具）与 body.py（身体工具）之间循环导入。
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict

from .ha import HomeAssistant
from .policy import Identity


@dataclass(frozen=True)
class ToolContext:
    identity: Identity
    request_id: uuid.UUID
    ha: HomeAssistant
    body: Any = None  # BodyController；只在身体子系统装配后存在
    config: Any = None  # HubConfig；工具需要查成员/身体/权限配置时用
    notifier: Any = None  # Notifier；notify 工具用
    child: Any = None  # ChildStore；child.record / child.read 用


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
