"""HTTP 辅助：取 Bearer token、客户端地址、应用对象与严格请求体。

MCP 中间件、管理接口、家庭 App 接口共用一份，避免各自实现后行为慢慢分叉。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from fastapi import Request
from pydantic import BaseModel, ConfigDict
from starlette.types import Scope


def bearer(headers: Mapping[str, str]) -> str | None:
    value = headers.get("authorization")
    if not value:
        return None
    scheme, _, token = value.partition(" ")
    return token.strip() if scheme.lower() == "bearer" else None


def client_ip_of_scope(scope: Scope) -> str | None:
    client = scope.get("client")
    return client[0] if client else None


def client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def hub_of(request: Request) -> Any:
    return request.app.state.hub


class StrictBody(BaseModel):
    """接口请求体：不接受未声明的字段。"""

    model_config = ConfigDict(extra="forbid")
