"""Hub 组合根：把配置、数据库、HA、账号、聊天、审批与工具执行装到一起。

对外仍是一个 Hub 对象；身份识别留在这里，工具执行委托给 execution.ToolExecutor，
待确认项的数据访问在 approvals.ApprovalStore。后续再拆时按同样的方式往外挪，
不要在这个类里继续堆业务逻辑。
"""

from __future__ import annotations

import uuid
from typing import Any
from zoneinfo import ZoneInfo

from psycopg_pool import AsyncConnectionPool

from .accounts import AccountService
from .approvals import ApprovalStore
from .audit import AuditLog, AuditRecord
from .body import BodyBridge, BodyController, NullBodyBridge
from .chat import ChatBackend, MockChatBackend
from .child import ChildStore
from .config import HubConfig
from .content import Catalog
from .errors import ToolError
from .execution import ToolExecutor, ToolOutcome
from .ha import HomeAssistant
from .notifications import InboxNotifier, Notifier, NotificationStore
from .policy import Identity, resolve_identity
from .tokens import TokenStore
from .tools import ToolSpec, build_registry

__all__ = ["Hub", "Notifier", "ToolError", "ToolOutcome"]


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
        body_bridge: BodyBridge | None = None,
        catalog: Catalog | None = None,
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
        self.accounts = accounts or AccountService(pool, config, None)
        self.body = BodyController(config, catalog or Catalog(), body_bridge or NullBodyBridge())
        self.child = ChildStore(pool)
        self.executor = ToolExecutor(
            config=config,
            audit=self.audit,
            ha=ha,
            approvals=self.approvals,
            notifier=lambda: self.notifier,
            registry=self.registry,
            approval_ttl_seconds=lambda: self.approval_ttl_seconds,
            tool_timeout_seconds=lambda: self.tool_timeout_seconds,
            body=self.body,
            child=self.child,
        )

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
        await self.write_audit(
            AuditRecord(event="auth_failed", reason=reason, status="denied", client_ip=client_ip, detail={"path": path})
        )

    # ---- 工具（委托给 ToolExecutor） ----

    def visible_tools(self, identity: Identity) -> list[ToolSpec]:
        return self.executor.visible_tools(identity)

    async def list_tools(self, identity: Identity, *, client_ip: str | None = None) -> list[ToolSpec]:
        return await self.executor.list_tools(identity, client_ip=client_ip)

    async def call(
        self, identity: Identity, mcp_name: str, raw_args: dict[str, Any] | None, *, client_ip: str | None = None
    ) -> ToolOutcome:
        return await self.executor.call(identity, mcp_name, raw_args, client_ip=client_ip)

    async def confirm_approval(
        self, identity: Identity, approval_id: uuid.UUID, request_id: uuid.UUID, *, client_ip: str | None = None
    ) -> Any:
        return await self.executor.confirm_approval(identity, approval_id, request_id, client_ip=client_ip)

    async def write_audit(self, rec: AuditRecord) -> None:
        await self.executor.write_audit(rec)
