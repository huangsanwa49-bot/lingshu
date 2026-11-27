"""用只读账号查审计表。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from psycopg import sql
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

PAGE_SIZE = 100

EVENTS = (
    "tool_call", "tool_result", "tools_list", "approval_executed",
    "auth_failed", "login", "logout", "admin", "chat",
)  # fmt: skip
STATUSES = ("started", "ok", "error", "denied", "pending")
DECISIONS = ("allow", "deny", "confirm")


@dataclass
class AuditFilter:
    since: datetime | None = None
    until: datetime | None = None
    member: str | None = None
    profile: str | None = None
    event: str | None = None
    tool: str | None = None  # 前缀匹配
    status: str | None = None
    decision: str | None = None
    request_id: str | None = None
    before_id: int | None = None

    def where(self) -> tuple[sql.Composable, list[Any]]:
        parts: list[sql.Composable] = []
        params: list[Any] = []

        def eq(col: str, value: Any) -> None:
            parts.append(sql.SQL("{} = %s").format(sql.Identifier(col)))
            params.append(value)

        if self.since:
            parts.append(sql.SQL("ts >= %s"))
            params.append(self.since)
        if self.until:
            parts.append(sql.SQL("ts < %s"))
            params.append(self.until)
        for col in ("member", "profile", "event", "status", "decision"):
            value = getattr(self, col)
            if value:
                eq(col, value)
        if self.tool:
            escaped = self.tool.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            parts.append(sql.SQL("tool LIKE %s"))
            params.append(escaped + "%")
        if self.request_id:
            parts.append(sql.SQL("request_id::text = %s"))
            params.append(self.request_id)
        if self.before_id:
            parts.append(sql.SQL("id < %s"))
            params.append(self.before_id)
        if not parts:
            return sql.SQL(""), params
        return sql.SQL("WHERE ") + sql.SQL(" AND ").join(parts), params


@dataclass
class Overview:
    hours: int
    tool_calls: int = 0
    denied: int = 0
    pending: int = 0
    errors: int = 0
    auth_failed: int = 0
    login_failed: int = 0
    p95_ms: float | None = None
    hourly: list[tuple[datetime, int]] = field(default_factory=list)
    recent_denials: list[dict[str, Any]] = field(default_factory=list)
    db_size_bytes: int | None = None
    audit_rows: int | None = None
    oldest: datetime | None = None


class AuditDB:
    def __init__(self, pool: AsyncConnectionPool):
        self.pool = pool

    async def ping(self) -> bool:
        try:
            async with self.pool.connection() as conn:
                await conn.execute("SELECT 1")
            return True
        except Exception:
            return False

    async def search(self, f: AuditFilter, limit: int = PAGE_SIZE) -> list[dict[str, Any]]:
        where, params = f.where()
        query = sql.SQL("SELECT * FROM audit_log {} ORDER BY id DESC LIMIT %s").format(where)
        async with self.pool.connection() as conn:
            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(query, [*params, limit])
            return await cur.fetchall()

    async def request_rows(self, request_id: str) -> list[dict[str, Any]]:
        return list(reversed(await self.search(AuditFilter(request_id=request_id), limit=50)))

    async def distinct(self, column: str, days: int = 90) -> list[str]:
        """筛选下拉框的候选值（近 N 天出现过的）。"""
        if column not in ("member", "profile", "tool"):
            raise ValueError(column)
        query = sql.SQL(
            "SELECT DISTINCT {col} FROM audit_log WHERE ts > now() - %s AND {col} IS NOT NULL ORDER BY 1 LIMIT 200"
        ).format(col=sql.Identifier(column))
        async with self.pool.connection() as conn:
            cur = await conn.execute(query, (timedelta(days=days),))
            return [r[0] for r in await cur.fetchall()]

    async def overview(self, hours: int = 24) -> Overview:
        o = Overview(hours=hours)
        span = timedelta(hours=hours)
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                """
                SELECT
                  count(*) FILTER (WHERE event = 'tool_call'),
                  count(*) FILTER (WHERE event = 'tool_call' AND status = 'denied'),
                  count(*) FILTER (WHERE event = 'tool_call' AND status = 'pending'),
                  count(*) FILTER (WHERE event = 'tool_result' AND status = 'error'),
                  count(*) FILTER (WHERE event = 'auth_failed'),
                  count(*) FILTER (WHERE event = 'login' AND status = 'denied'),
                  percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms)
                    FILTER (WHERE event = 'tool_result' AND duration_ms IS NOT NULL)
                FROM audit_log WHERE ts > now() - %s
                """,
                (span,),
            )
            row = await cur.fetchone()
            assert row is not None
            o.tool_calls, o.denied, o.pending, o.errors, o.auth_failed, o.login_failed, o.p95_ms = row

            cur = await conn.execute(
                """
                SELECT h.hour, count(a.id)
                FROM generate_series(date_trunc('hour', now()) - (%s - 1) * interval '1 hour',
                                     date_trunc('hour', now()), interval '1 hour') AS h(hour)
                LEFT JOIN audit_log a
                  ON a.event = 'tool_call' AND a.ts >= h.hour AND a.ts < h.hour + interval '1 hour'
                GROUP BY h.hour ORDER BY h.hour
                """,
                (hours,),
            )
            o.hourly = [(r[0], r[1]) for r in await cur.fetchall()]

            cur = conn.cursor(row_factory=dict_row)
            await cur.execute(
                "SELECT id, ts, request_id, event, profile, member, tool, risk, reason FROM audit_log"
                " WHERE status = 'denied' AND ts > now() - %s ORDER BY id DESC LIMIT 8",
                (span,),
            )
            o.recent_denials = await cur.fetchall()

            cur = await conn.execute(
                "SELECT pg_database_size(current_database()), (SELECT count(*) FROM audit_log),"
                " (SELECT min(ts) FROM audit_log)"
            )
            row = await cur.fetchone()
            assert row is not None
            o.db_size_bytes, o.audit_rows, o.oldest = row
        return o


def utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
