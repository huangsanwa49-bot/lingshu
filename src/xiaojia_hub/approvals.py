"""高风险操作的待确认项：创建、校验、标记已确认。

语音等低可信度入口发起 R3 时只生成待确认项，本人在手机上用 L3 身份确认后才执行。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from .errors import ToolError
from .policy import Identity


@dataclass(frozen=True)
class PendingApproval:
    id: uuid.UUID
    profile: str
    tool: str
    args: dict[str, Any]
    created_at: datetime
    expires_at: datetime


class ApprovalStore:
    def __init__(self, pool: AsyncConnectionPool):
        self._pool = pool

    async def create(self, identity: Identity, tool: str, args: dict[str, Any], ttl: int) -> uuid.UUID:
        approval_id = uuid.uuid4()
        async with self._pool.connection() as conn:
            await conn.execute(
                "INSERT INTO approvals (id, member, profile, tool, args, expires_at)"
                " VALUES (%s, %s, %s, %s, %s, now() + %s)",
                (approval_id, identity.member, identity.profile, tool, Jsonb(args), timedelta(seconds=ttl)),
            )
        return approval_id

    async def claim(self, approval_id: uuid.UUID, identity: Identity) -> tuple[str, dict[str, Any]]:
        """校验并把待确认项标为已确认；返回（工具名，参数）。"""
        async with self._pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                "SELECT member, tool, args, status, expires_at < now() FROM approvals WHERE id = %s FOR UPDATE",
                (approval_id,),
            )
            row = await cur.fetchone()
            if row is None:
                raise ToolError("待确认项不存在")
            member, tool, args, status, expired = row
            if member != identity.member:
                raise ToolError("只能由发起人本人确认")
            if status != "pending":
                raise ToolError("该待确认项已处理")
            if expired:
                raise ToolError("待确认项已过期，请重新发起")
            await conn.execute(
                "UPDATE approvals SET status = 'confirmed', confirmed_at = now(), confirmed_by_profile = %s"
                " WHERE id = %s",
                (identity.profile, approval_id),
            )
        return tool, args

    async def list_pending(self, member: str) -> list[PendingApproval]:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "SELECT id, profile, tool, args, created_at, expires_at FROM approvals"
                " WHERE member = %s AND status = 'pending' AND expires_at > now()"
                " ORDER BY created_at DESC LIMIT 50",
                (member,),
            )
            return [PendingApproval(*row) for row in await cur.fetchall()]
