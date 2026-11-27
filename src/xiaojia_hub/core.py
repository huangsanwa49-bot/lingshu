"""Hub 的工具调用流程：token → 身份 → 权限判定 → 审计 → 执行 → 审计。

每次调用都重新判定权限，不只在入口校验一次（方案 3.2）。
执行前的审计写不进去就不执行；执行后的审计失败只记错误日志（动作已发生，无法撤回）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Protocol

from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel, ValidationError
from zoneinfo import ZoneInfo

from .accounts import AccountService
from .audit import AuditLog, AuditRecord, should_redact
from .chat import ChatBackend, MockChatBackend
from .config import HubConfig
from .ha import HAError, HomeAssistant
from .notifications import InboxNotifier, Kind, NotificationStore
from .policy import Decision, Identity, Verdict, evaluate, resolve_identity
from .tokens import TokenStore
from .tools import ToolContext, ToolSpec, build_registry

log = logging.getLogger(__name__)


class ToolError(Exception):
    """可以原样告诉调用方的错误。"""


class Notifier(Protocol):
    async def notify(self, member: str, text: str, *, kind: Kind = "info", title: str | None = None) -> None: ...


class LogNotifier:
    """只写日志（调试用）。"""

    async def notify(self, member: str, text: str, *, kind: Kind = "info", title: str | None = None) -> None:
        log.warning("通知 %s（%s）：%s", member, kind, text)


@dataclass(frozen=True)
class ToolOutcome:
    status: str  # ok / error / denied / pending
    data: Any = None
    message: str | None = None

    @property
    def is_error(self) -> bool:
        return self.status in ("error", "denied")

    def as_text(self) -> str:
        if self.status == "ok":
            return json.dumps(self.data, ensure_ascii=False, default=str)
        return json.dumps({"status": self.status, "message": self.message, **(self.data or {})}, ensure_ascii=False)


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


class Hub:
    def __init__(
        self,
        config: HubConfig,
        pool: AsyncConnectionPool,
        ha: HomeAssistant,
        *,
        notifier: Notifier | None = None,
        approval_ttl_seconds: int = 120,
        tool_timeout_seconds: float = 10.0,
        tools: tuple[ToolSpec, ...] | None = None,
        accounts: AccountService | None = None,
        chat: ChatBackend | None = None,
        timezone: str = "Asia/Shanghai",
    ):
        self.config = config
        self.pool = pool
        self.ha = ha
        self.tokens = TokenStore(pool)
        self.audit = AuditLog(pool)
        self.approvals = ApprovalStore(pool)
        self.notifications = NotificationStore(pool)
        # 默认写进成员收件箱，由家庭 App 取走播报
        self.notifier = notifier or InboxNotifier(self.notifications)
        self.timezone = timezone
        self.chat: ChatBackend = chat or MockChatBackend(config, ha, ZoneInfo(timezone))
        self.approval_ttl_seconds = approval_ttl_seconds
        self.tool_timeout_seconds = tool_timeout_seconds
        self.registry = build_registry(tools) if tools is not None else build_registry()
        self._by_policy_name = {t.name: t for t in self.registry.values()}
        self.accounts = accounts or AccountService(pool, config, None)

    # ---- 身份 ----

    async def authenticate(self, token: str | None) -> Identity | None:
        if not token:
            return None
        profile = await self.tokens.resolve(token)
        if profile is None:
            return None
        # profile 可能已从配置中删除，此时 token 失效
        return resolve_identity(self.config, profile)

    async def audit_auth_failure(self, reason: str, *, client_ip: str | None, path: str) -> None:
        try:
            await self.audit.write(
                AuditRecord(event="auth_failed", reason=reason, status="denied", client_ip=client_ip, detail={"path": path})
            )
        except Exception:
            log.exception("写审计失败（auth_failed）")

    # ---- 工具 ----

    def visible_tools(self, identity: Identity) -> list[ToolSpec]:
        """只列出该身份可能用得上的工具（允许或需确认）；真正执行时仍逐次判定。"""
        return [
            t for t in self.registry.values() if evaluate(self.config, identity, t.name, {}).decision is not Decision.DENY
        ]

    async def list_tools(self, identity: Identity, *, client_ip: str | None = None) -> list[ToolSpec]:
        tools = self.visible_tools(identity)
        try:
            await self.audit.write(
                AuditRecord(event="tools_list", status="ok", client_ip=client_ip, detail={"count": len(tools)}).with_identity(identity)
            )
        except Exception:
            log.exception("写审计失败（tools_list）")
        return tools

    async def call(
        self, identity: Identity, mcp_name: str, raw_args: dict[str, Any] | None, *, client_ip: str | None = None
    ) -> ToolOutcome:
        request_id = uuid.uuid4()
        raw_args = raw_args or {}
        spec = self.registry.get(mcp_name)
        rec = AuditRecord(event="tool_call", request_id=request_id, client_ip=client_ip).with_identity(identity)

        if spec is None:
            rec.tool, rec.decision, rec.status, rec.reason = mcp_name, Decision.DENY.value, "denied", "工具不存在"
            await self._write_quietly(rec.with_args(raw_args, redact=True))
            return ToolOutcome("denied", message="工具不存在")
        rec.tool = spec.name

        try:
            parsed = spec.args_model.model_validate(raw_args)
        except ValidationError as e:
            verdict = evaluate(self.config, identity, spec.name, {})
            self._fill_verdict(rec, verdict, raw_args)
            rec.status, rec.error = "error", "参数无效"
            await self._write_quietly(rec)
            return ToolOutcome("error", message=f"参数无效：{_validation_summary(e)}")
        args = parsed.model_dump(mode="json")

        verdict = evaluate(self.config, identity, spec.name, args)
        self._fill_verdict(rec, verdict, args)

        if verdict.decision is Decision.DENY:
            rec.status = "denied"
            await self._write_quietly(rec)
            return ToolOutcome("denied", message=f"拒绝：{verdict.reason}")

        if verdict.decision is Decision.CONFIRM:
            approval_id = await self.approvals.create(identity, spec.name, args, self.approval_ttl_seconds)
            rec.status, rec.detail = "pending", {"approval_id": str(approval_id)}
            await self._write_quietly(rec)
            assert identity.member is not None
            try:
                await self.notifier.notify(
                    identity.member,
                    f"灵枢系统收到一条需要你确认的操作：{spec.description}（{spec.name}）。"
                    f"{self.approval_ttl_seconds // 60} 分钟内确认即可执行。待确认项：{approval_id}",
                    kind="approval",
                    title="有一项操作等你确认",
                )
            except Exception:
                log.exception("发送待确认通知失败")
            return ToolOutcome(
                "pending",
                data={"approval_id": str(approval_id)},
                message="这项操作需要本人在手机上确认，已发送确认请求",
            )

        return await self._run(spec, identity, parsed, rec)

    async def confirm_approval(self, identity: Identity, approval_id: uuid.UUID, request_id: uuid.UUID) -> Any:
        """approval.confirm 的实现：校验同一成员、未过期，再以确认人（L3 本人）的身份重新判定并执行。"""
        tool, args = await self.approvals.claim(approval_id, identity)
        spec = self._by_policy_name.get(tool)
        if spec is None:
            raise ToolError("待确认的工具已下线")
        verdict = evaluate(self.config, identity, spec.name, args)
        rec = AuditRecord(
            event="approval_executed", request_id=request_id, tool=spec.name, detail={"approval_id": str(approval_id)}
        ).with_identity(identity)
        self._fill_verdict(rec, verdict, args)
        if not verdict.allowed:
            rec.status = "denied"
            await self._write_quietly(rec)
            raise ToolError(f"拒绝：{verdict.reason}")
        outcome = await self._run(spec, identity, spec.args_model.model_validate(args), rec)
        if outcome.status != "ok":
            raise ToolError(outcome.message or "执行失败")
        return {"approval_id": str(approval_id), "tool": spec.name, "result": outcome.data}

    # ---- 内部 ----

    def _fill_verdict(self, rec: AuditRecord, verdict: Verdict, args: dict[str, Any]) -> None:
        rec.risk, rec.decision, rec.reason = verdict.risk, verdict.decision.value, verdict.reason
        redact_flag = verdict.tool_policy.redact_args if verdict.tool_policy else True
        rec.with_args(args, redact=should_redact(verdict.risk, redact_flag))

    async def _run(self, spec: ToolSpec, identity: Identity, parsed: BaseModel, rec: AuditRecord) -> ToolOutcome:
        rec.status = "started"
        try:
            await self.audit.write(rec)
        except Exception:
            log.exception("写审计失败，拒绝执行 %s", spec.name)
            return ToolOutcome("error", message="审计不可用，暂不执行")

        ctx = ToolContext(identity=identity, request_id=rec.request_id, ha=self.ha, hub=self)
        t0 = time.perf_counter()
        status, data, error = "ok", None, None
        try:
            async with asyncio.timeout(self.tool_timeout_seconds):
                data = await spec.handler(ctx, parsed)
        except (ToolError, HAError) as e:
            status, error = "error", str(e)
        except TimeoutError:
            status, error = "error", "执行超时"
        except Exception:
            log.exception("工具 %s 执行出错", spec.name)
            status, error = "error", "内部错误"
        duration_ms = (time.perf_counter() - t0) * 1000

        result = AuditRecord(
            event="tool_result",
            request_id=rec.request_id,
            tool=rec.tool,
            risk=rec.risk,
            status=status,
            error=error,
            duration_ms=duration_ms,
            client_ip=rec.client_ip,
            detail=rec.detail,
        ).with_identity(identity)
        await self._write_quietly(result)
        if status == "ok":
            return ToolOutcome("ok", data=data)
        return ToolOutcome("error", message=error)

    async def write_audit(self, rec: AuditRecord) -> None:
        """写审计；失败只记错误日志（用于动作已发生或不执行动作的记录）。"""
        await self._write_quietly(rec)

    async def _write_quietly(self, rec: AuditRecord) -> None:
        try:
            await self.audit.write(rec)
        except Exception:
            log.exception("写审计失败（%s %s）", rec.event, rec.tool)


def _validation_summary(e: ValidationError) -> str:
    return "; ".join(f"{'.'.join(map(str, err['loc'])) or '参数'}: {err['msg']}" for err in e.errors()[:5])
