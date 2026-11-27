"""只追加审计（方案 7.5）。写 PostgreSQL，同时以 JSON 行写到日志，由容器日志进入 Loki。"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any

from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from .policy import Identity

log = logging.getLogger("xiaojia.audit")

_COLUMNS = (
    "request_id", "event", "profile", "member", "system_role", "trust", "body", "tool", "risk",
    "decision", "reason", "args", "args_digest", "status", "error", "duration_ms", "client_ip", "detail",
)  # fmt: skip


def args_digest(args: dict[str, Any]) -> str:
    canonical = json.dumps(args, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def should_redact(risk: str | None, redact_args: bool) -> bool:
    """R2 个人内容只记哈希；未知风险（未登记的工具）也按保密处理。"""
    return redact_args or risk is None or risk == "R2"


@dataclass
class AuditRecord:
    event: str
    request_id: uuid.UUID = field(default_factory=uuid.uuid4)
    profile: str | None = None
    member: str | None = None
    system_role: str | None = None
    trust: str | None = None
    body: str | None = None
    tool: str | None = None
    risk: str | None = None
    decision: str | None = None
    reason: str | None = None
    args: dict[str, Any] | None = None
    args_digest: str | None = None
    status: str | None = None
    error: str | None = None
    duration_ms: float | None = None
    client_ip: str | None = None
    detail: dict[str, Any] | None = None

    def with_identity(self, identity: Identity | None) -> AuditRecord:
        if identity is not None:
            self.profile = identity.profile
            self.member = identity.member
            self.system_role = identity.system_role
            self.trust = identity.trust
            self.body = identity.body
        return self

    def with_args(self, args: dict[str, Any], *, redact: bool) -> AuditRecord:
        self.args_digest = args_digest(args)
        self.args = None if redact else args
        return self


class AuditLog:
    def __init__(self, pool: AsyncConnectionPool):
        self._pool = pool

    async def write(self, rec: AuditRecord) -> None:
        """写入失败时抛异常；调用方据此决定是否继续执行（执行前的审计失败则拒绝执行）。"""
        values = asdict(rec)
        params = [Jsonb(values[c]) if c in ("args", "detail") and values[c] is not None else values[c] for c in _COLUMNS]
        async with self._pool.connection() as conn:
            await conn.execute(
                f"INSERT INTO audit_log ({', '.join(_COLUMNS)}) VALUES ({', '.join(['%s'] * len(_COLUMNS))})",
                params,
            )
        log.info(json.dumps({k: v for k, v in values.items() if v is not None}, ensure_ascii=False, default=str))
