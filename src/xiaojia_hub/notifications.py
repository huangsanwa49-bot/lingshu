"""成员通知收件箱。家庭 App 长轮询取通知，在悬浮小助理上播报。"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol

from psycopg_pool import AsyncConnectionPool

log = logging.getLogger(__name__)

Kind = Literal["info", "task", "approval", "alert"]


class Notifier(Protocol):
    async def notify(self, member: str, text: str, *, kind: Kind = "info", title: str | None = None) -> None: ...


@dataclass(frozen=True)
class Notification:
    id: int
    member: str
    kind: Kind
    title: str
    body: str
    created_at: datetime
    read_at: datetime | None


_COLS = "id, member, kind, title, body, created_at, read_at"


class NotificationStore:
    def __init__(self, pool: AsyncConnectionPool):
        self._pool = pool

    async def add(self, member: str, title: str, body: str = "", kind: Kind = "info") -> int:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO notifications (member, kind, title, body) VALUES (%s, %s, %s, %s) RETURNING id",
                (member, kind, title[:200], body[:2000]),
            )
            row = await cur.fetchone()
        assert row is not None
        return row[0]

    async def after(self, member: str, after_id: int, limit: int = 50) -> list[Notification]:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                f"SELECT {_COLS} FROM notifications WHERE member = %s AND id > %s ORDER BY id LIMIT %s",
                (member, after_id, limit),
            )
            return [Notification(*r) for r in await cur.fetchall()]

    async def wait_after(self, member: str, after_id: int, wait_seconds: float, poll: float = 2.0) -> list[Notification]:
        """长轮询：有新通知立即返回，否则最多等 wait_seconds。"""
        deadline = time.monotonic() + wait_seconds
        while True:
            items = await self.after(member, after_id)
            if items or time.monotonic() >= deadline:
                return items
            await asyncio.sleep(min(poll, max(0.0, deadline - time.monotonic())))

    async def latest_id(self, member: str) -> int:
        async with self._pool.connection() as conn:
            cur = await conn.execute("SELECT coalesce(max(id), 0) FROM notifications WHERE member = %s", (member,))
            row = await cur.fetchone()
        return row[0] if row else 0

    async def unread_count(self, member: str) -> int:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "SELECT count(*) FROM notifications WHERE member = %s AND read_at IS NULL", (member,)
            )
            row = await cur.fetchone()
        return row[0] if row else 0

    async def mark_read(self, member: str, notification_id: int) -> bool:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE notifications SET read_at = now() WHERE id = %s AND member = %s AND read_at IS NULL",
                (notification_id, member),
            )
            return cur.rowcount == 1


class InboxNotifier:
    """默认的通知方式：写进成员收件箱，由家庭 App 取走播报。"""

    def __init__(self, store: NotificationStore):
        self._store = store

    async def notify(self, member: str, text: str, *, kind: Kind = "info", title: str | None = None) -> None:
        await self._store.add(member, title or text[:40], text, kind)
        log.info("已通知 %s（%s）", member, kind)
