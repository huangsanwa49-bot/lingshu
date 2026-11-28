"""查 Loki：按服务标签与关键字拼 LogQL，调 query_range。"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx

RANGES = {"15m": 15 * 60, "1h": 3600, "6h": 6 * 3600, "24h": 24 * 3600, "7d": 7 * 86400}
_LABEL_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")


class LokiError(Exception):
    pass


@dataclass(frozen=True)
class LogLine:
    ts: datetime
    labels: dict[str, str]
    line: str


def logql_string(value: str) -> str:
    """LogQL 的双引号字符串字面量。"""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


def build_query(label: str, service: str | None, contains: str | None, level: str | None = None) -> str:
    if not _LABEL_RE.match(label):
        raise LokiError(f"标签名无效：{label}")
    selector = "{" + (f"{label}={logql_string(service)}" if service else f'{label}=~".+"') + "}"
    q = selector
    if contains:
        q += f" |= {logql_string(contains)}"
    if level:
        q += f" |~ {logql_string('(?i)' + re.escape(level))}"
    return q


class Loki:
    def __init__(self, base_url: str, *, transport: httpx.AsyncBaseTransport | None = None, timeout: float = 10.0):
        self._client = httpx.AsyncClient(base_url=base_url.rstrip("/"), transport=transport, timeout=timeout)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _get(self, path: str, params: dict[str, Any]) -> Any:
        try:
            r = await self._client.get(path, params=params)
        except httpx.HTTPError as e:
            raise LokiError(f"连不上 Loki：{type(e).__name__}") from e
        if r.status_code != 200:
            raise LokiError(f"Loki 返回 {r.status_code}：{r.text[:300]}")
        return r.json()

    async def label_values(self, label: str, seconds: int = 7 * 86400) -> list[str]:
        if not _LABEL_RE.match(label):
            raise LokiError(f"标签名无效：{label}")
        now = time.time_ns()
        data = await self._get(f"/loki/api/v1/label/{label}/values", {"start": now - seconds * 10**9, "end": now})
        return sorted(data.get("data") or [])

    async def query(self, logql: str, seconds: int, limit: int = 200) -> list[LogLine]:
        now = time.time_ns()
        data = await self._get(
            "/loki/api/v1/query_range",
            {"query": logql, "start": now - seconds * 10**9, "end": now, "limit": limit, "direction": "backward"},
        )
        lines: list[LogLine] = []
        for stream in data.get("data", {}).get("result", []):
            labels = stream.get("stream", {})
            for ts, line in stream.get("values", []):
                lines.append(LogLine(datetime.fromtimestamp(int(ts) / 1e9, UTC), labels, line))
        lines.sort(key=lambda x: x.ts, reverse=True)
        return lines[:limit]
