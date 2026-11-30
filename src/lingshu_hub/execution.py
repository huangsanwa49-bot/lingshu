"""工具执行流程：权限判定 → 审计 → 执行 → 审计。

每次调用都重新判定权限，不只在入口校验一次（方案 3.2）。
执行前的审计写不进去就不执行；执行后的审计失败只记错误日志（动作已发生，无法撤回）。
这里只管工具执行；身份、账号、聊天仍由 Hub 组合。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError

from .approvals import ApprovalStore
from .audit import AuditLog, AuditRecord, should_redact
from .config import HubConfig
from .errors import ToolError
from .ha import HAError, HomeAssistant
from .notifications import Notifier
from .policy import Decision, Identity, Verdict, evaluate
from .tools import ToolContext, ToolSpec

log = logging.getLogger(__name__)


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


class ToolExecutor:
    """按身份执行工具；不持有配置以外的应用状态。"""

    def __init__(
        self,
        *,
        config: HubConfig,
        audit: AuditLog,
        ha: HomeAssistant,
        approvals: ApprovalStore,
        notifier: Callable[[], Notifier],
        registry: dict[str, ToolSpec],
        approval_ttl_seconds: Callable[[], int],
        tool_timeout_seconds: Callable[[], float],
        body: Any = None,
        child: Any = None,
    ):
        self._config = config
        self._audit = audit
        self._ha = ha
        self._approvals = approvals
        self._notifier = notifier  # 每次调用时取，运行中可以换通知方式
        self._registry = registry
        self._approval_ttl_seconds = approval_ttl_seconds
        self._tool_timeout_seconds = tool_timeout_seconds
        self._body = body
        self._child = child
        self._by_policy_name = {t.name: t for t in registry.values()}

    # ---- 对外 ----

    def visible_tools(self, identity: Identity) -> list[ToolSpec]:
        """只列出该身份可能用得上的工具（允许或需确认）；真正执行时仍逐次判定。"""
        return [
            t for t in self._registry.values() if evaluate(self._config, identity, t.name, {}).decision is not Decision.DENY
        ]

    async def list_tools(self, identity: Identity, *, client_ip: str | None = None) -> list[ToolSpec]:
        tools = self.visible_tools(identity)
        try:
            await self._audit.write(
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
        spec = self._registry.get(mcp_name)
        rec = AuditRecord(event="tool_call", request_id=request_id, client_ip=client_ip).with_identity(identity)

        if spec is None:
            rec.tool, rec.decision, rec.status, rec.reason = mcp_name, Decision.DENY.value, "denied", "工具不存在"
            await self.write_audit(rec.with_args(raw_args, redact=True))
            return ToolOutcome("denied", message="工具不存在")
        rec.tool = spec.name

        try:
            parsed = spec.args_model.model_validate(raw_args)
        except ValidationError as e:
            verdict = evaluate(self._config, identity, spec.name, {})
            self._fill_verdict(rec, verdict, raw_args)
            rec.status, rec.error = "error", "参数无效"
            await self.write_audit(rec)
            return ToolOutcome("error", message=f"参数无效：{_validation_summary(e)}")
        args = parsed.model_dump(mode="json")

        verdict = evaluate(self._config, identity, spec.name, args)
        self._fill_verdict(rec, verdict, args)

        if verdict.decision is Decision.DENY:
            rec.status = "denied"
            await self.write_audit(rec)
            return ToolOutcome("denied", message=f"拒绝：{verdict.reason}")

        if verdict.decision is Decision.CONFIRM:
            ttl = self._approval_ttl_seconds()
            approval_id = await self._approvals.create(identity, spec.name, args, ttl)
            rec.status, rec.detail = "pending", {"approval_id": str(approval_id)}
            await self.write_audit(rec)
            assert identity.member is not None
            try:
                await self._notifier().notify(
                    identity.member,
                    f"lingshu 收到一条需要你确认的操作：{spec.description}（{spec.name}）。"
                    f"{ttl // 60} 分钟内确认即可执行。待确认项：{approval_id}",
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

    async def confirm_approval(
        self, identity: Identity, approval_id: uuid.UUID, request_id: uuid.UUID, *, client_ip: str | None = None
    ) -> Any:
        """家庭 App 的确认接口：校验同一成员、未过期，再以确认人（L3 本人）的身份重新判定并执行。"""
        tool, args = await self._approvals.claim(approval_id, identity)
        spec = self._by_policy_name.get(tool)
        if spec is None:
            raise ToolError("待确认的工具已下线")
        verdict = evaluate(self._config, identity, spec.name, args)
        rec = AuditRecord(
            event="approval_executed",
            request_id=request_id,
            tool=spec.name,
            client_ip=client_ip,
            detail={"approval_id": str(approval_id)},
        ).with_identity(identity)
        self._fill_verdict(rec, verdict, args)
        # ALLOW 或 CONFIRM 都可以执行：走到这里说明待确认项刚被本人认领，
        # CONFIRM 指的就是这次确认要放行的动作，不能再生成一个新的待确认项。
        if verdict.decision is Decision.DENY:
            rec.status = "denied"
            await self.write_audit(rec)
            raise ToolError(f"拒绝：{verdict.reason}")
        try:
            parsed = spec.args_model.model_validate(args)
        except ValidationError as e:
            raise ToolError(f"待确认的参数已失效，请重新发起：{_validation_summary(e)}") from e
        outcome = await self._run(spec, identity, parsed, rec)
        if outcome.status != "ok":
            raise ToolError(outcome.message or "执行失败")
        return {"approval_id": str(approval_id), "tool": spec.name, "result": outcome.data}

    async def write_audit(self, rec: AuditRecord) -> None:
        """写审计；失败只记错误日志（用于动作已发生或不执行动作的记录）。"""
        try:
            await self._audit.write(rec)
        except Exception:
            log.exception("写审计失败（%s %s）", rec.event, rec.tool)

    # ---- 内部 ----

    def _fill_verdict(self, rec: AuditRecord, verdict: Verdict, args: dict[str, Any]) -> None:
        rec.risk, rec.decision, rec.reason = verdict.risk, verdict.decision.value, verdict.reason
        redact_flag = verdict.tool_policy.redact_args if verdict.tool_policy else True
        rec.with_args(args, redact=should_redact(verdict.risk, redact_flag))

    async def _run(self, spec: ToolSpec, identity: Identity, parsed: BaseModel, rec: AuditRecord) -> ToolOutcome:
        rec.status = "started"
        try:
            await self._audit.write(rec)
        except Exception:
            log.exception("写审计失败，拒绝执行 %s", spec.name)
            return ToolOutcome("error", message="审计不可用，暂不执行")

        ctx = ToolContext(
            identity=identity,
            request_id=rec.request_id,
            ha=self._ha,
            body=self._body,
            config=self._config,
            notifier=self._notifier(),
            child=self._child,
        )
        t0 = time.perf_counter()
        status, data, error = "ok", None, None
        try:
            async with asyncio.timeout(self._tool_timeout_seconds()):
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
        await self.write_audit(result)
        if status == "ok":
            return ToolOutcome("ok", data=data)
        return ToolOutcome("error", message=error)


def _validation_summary(e: ValidationError) -> str:
    return "; ".join(f"{'.'.join(map(str, err['loc'])) or '参数'}: {err['msg']}" for err in e.errors()[:5])
