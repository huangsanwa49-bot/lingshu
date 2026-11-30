"""育儿记录工具：child.record / child.read。

写入者是监护人（policy 里 guardians_only 已把关），事件预筛服务用低可信度的监护人
profile（如 nursery）经 MCP 调用。记录只追加，应用账号只有 SELECT/INSERT。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
from pydantic import Field

from .toolspec import ToolContext, ToolSpec, _Args

_COLS = "id, child_id, kind, note, meta, recorded_by, created_at"


@dataclass(frozen=True)
class ChildRecord:
    id: int
    child_id: str
    kind: str
    note: str | None
    meta: dict[str, Any]
    recorded_by: str
    created_at: datetime


class ChildStore:
    def __init__(self, pool: AsyncConnectionPool):
        self._pool = pool

    async def record(
        self, child_id: str, kind: str, *, note: str | None = None, meta: dict[str, Any] | None = None, recorded_by: str
    ) -> int:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO child_records (child_id, kind, note, meta, recorded_by) "
                "VALUES (%s, %s, %s, %s, %s) RETURNING id",
                (child_id, kind, note[:500] if note else None, Jsonb(meta or {}), recorded_by),
            )
            row = await cur.fetchone()
        assert row is not None
        return row[0]

    async def list(self, child_id: str, *, kind: str | None = None, limit: int = 100) -> list[ChildRecord]:
        q = f"SELECT {_COLS} FROM child_records WHERE child_id = %s"
        params: list[Any] = [child_id]
        if kind is not None:
            q += " AND kind = %s"
            params.append(kind)
        q += " ORDER BY id DESC LIMIT %s"
        params.append(limit)
        async with self._pool.connection() as conn:
            cur = await conn.execute(q, params)
            return [ChildRecord(*r) for r in await cur.fetchall()]


def _store(ctx: ToolContext) -> ChildStore:
    if ctx.child is None:
        from .errors import ToolError

        raise ToolError("育儿记录未装配")
    return ctx.child


class RecordArgs(_Args):
    child_id: str = Field(max_length=64)
    kind: str = Field(max_length=64)
    note: str | None = Field(default=None, max_length=500)
    meta: dict[str, Any] | None = None


class ReadArgs(_Args):
    child_id: str = Field(max_length=64)
    kind: str | None = Field(default=None, max_length=64)
    limit: int = Field(default=100, ge=1, le=500)


async def _record(ctx: ToolContext, a: RecordArgs) -> Any:
    recorded_by = ctx.identity.member or ctx.identity.system_role or ctx.identity.profile
    rec_id = await _store(ctx).record(a.child_id, a.kind, note=a.note, meta=a.meta, recorded_by=recorded_by)
    return {"id": rec_id, "child_id": a.child_id, "kind": a.kind}


async def _read(ctx: ToolContext, a: ReadArgs) -> Any:
    rows = await _store(ctx).list(a.child_id, kind=a.kind, limit=a.limit)
    return {"records": [_row(r) for r in rows]}


def _row(r: ChildRecord) -> dict[str, Any]:
    return {
        "id": r.id,
        "child_id": r.child_id,
        "kind": r.kind,
        "note": r.note,
        "meta": r.meta,
        "recorded_by": r.recorded_by,
        "created_at": r.created_at.isoformat(),
    }


CHILD_TOOLS: tuple[ToolSpec, ...] = (
    ToolSpec("child.record", "为监护对象记一条育儿记录（哭闹、咿呀、喂养、睡眠、里程碑等）。", RecordArgs, _record),
    ToolSpec("child.read", "读取监护对象的育儿记录，可按类型筛选。", ReadArgs, _read),
)
