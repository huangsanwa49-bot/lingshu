"""服务探测：按 services.yaml 里的地址，HTTP 或 TCP 探一下在不在线。

门户不挂 Docker socket（挂了等于给 root 权限），所以看不到容器本身，只看服务是否在响应。
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, model_validator

from lingshu_common.yamlload import load_yaml

State = Literal["up", "degraded", "down", "unconfigured"]


class Service(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    group: str = "其他"
    kind: Literal["http", "tcp"]
    url: str | None = None
    host: str | None = None
    port: int | None = None
    expect: list[int] = Field(default_factory=lambda: [200])  # HTTP：哪些状态码算在线
    enabled: bool = True
    note: str | None = None

    @model_validator(mode="after")
    def _target(self) -> Service:
        if self.kind == "http" and not self.url:
            raise ValueError(f"{self.name}：http 探测需要 url")
        if self.kind == "tcp" and (not self.host or not self.port):
            raise ValueError(f"{self.name}：tcp 探测需要 host 与 port")
        return self

    @property
    def target(self) -> str:
        return self.url if self.kind == "http" else f"{self.host}:{self.port}"  # type: ignore[return-value]


class ServiceList(BaseModel):
    model_config = ConfigDict(extra="forbid")
    services: list[Service] = Field(default_factory=list)


@dataclass(frozen=True)
class ProbeResult:
    service: Service
    state: State
    latency_ms: float | None = None
    detail: str = ""


def load_services(path: Path) -> list[Service]:
    if not path.exists():
        return []
    return ServiceList.model_validate(load_yaml(path) or {}).services


SLOW_MS = 1000


async def _probe_http(client: httpx.AsyncClient, s: Service) -> ProbeResult:
    t0 = time.perf_counter()
    try:
        r = await client.get(s.url)  # type: ignore[arg-type]
    except httpx.TimeoutException:
        return ProbeResult(s, "down", None, "超时")
    except httpx.HTTPError as e:
        return ProbeResult(s, "down", None, f"连接失败（{type(e).__name__}）")
    ms = (time.perf_counter() - t0) * 1000
    if r.status_code not in s.expect:
        return ProbeResult(s, "degraded", ms, f"HTTP {r.status_code}")
    return ProbeResult(s, "degraded" if ms > SLOW_MS else "up", ms, f"HTTP {r.status_code}" + ("，响应慢" if ms > SLOW_MS else ""))


async def _probe_tcp(s: Service, timeout: float) -> ProbeResult:
    t0 = time.perf_counter()
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(s.host, s.port), timeout)
    except TimeoutError:
        return ProbeResult(s, "down", None, "超时")
    except OSError as e:
        return ProbeResult(s, "down", None, f"连接失败（{e.strerror or type(e).__name__}）")
    ms = (time.perf_counter() - t0) * 1000
    writer.close()
    with contextlib.suppress(OSError):
        await writer.wait_closed()
    return ProbeResult(s, "up", ms, "端口可连")


async def probe_all(
    services: list[Service], *, timeout: float = 3.0, transport: httpx.AsyncBaseTransport | None = None
) -> list[ProbeResult]:
    async with httpx.AsyncClient(timeout=timeout, transport=transport, follow_redirects=False) as client:

        async def one(s: Service) -> ProbeResult:
            if not s.enabled:
                return ProbeResult(s, "unconfigured", None, s.note or "未启用")
            if s.kind == "http":
                return await _probe_http(client, s)
            return await _probe_tcp(s, timeout)

        return list(await asyncio.gather(*(one(s) for s in services)))
