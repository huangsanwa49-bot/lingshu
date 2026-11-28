"""工具执行流程的单元测试（不需要数据库）。"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from xiaojia_hub.config import HubConfig
from xiaojia_hub.errors import ToolError
from xiaojia_hub.execution import ToolExecutor
from xiaojia_hub.ha import FakeHomeAssistant
from xiaojia_hub.policy import resolve_identity
from xiaojia_hub.tools import build_registry


class RecordingAudit:
    def __init__(self) -> None:
        self.records: list[Any] = []

    async def write(self, rec: Any) -> None:
        self.records.append(rec)


class FakeApprovals:
    def __init__(self) -> None:
        self.items: dict[uuid.UUID, dict[str, Any]] = {}

    async def create(self, identity: Any, tool: str, args: dict[str, Any], ttl: int) -> uuid.UUID:
        approval_id = uuid.uuid4()
        self.items[approval_id] = {"member": identity.member, "tool": tool, "args": args, "status": "pending"}
        return approval_id

    async def claim(self, approval_id: uuid.UUID, identity: Any) -> tuple[str, dict[str, Any]]:
        item = self.items[approval_id]
        if item["member"] != identity.member:
            raise ToolError("只能由发起人本人确认")
        if item["status"] != "pending":
            raise ToolError("该待确认项已处理")
        item["status"] = "confirmed"
        return item["tool"], item["args"]


class RecordingNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def notify(self, member: str, text: str, *, kind: str = "info", title: str | None = None) -> None:
        self.sent.append((member, text))


def make_executor(
    config: HubConfig, *, notifier_factory: Any = None
) -> tuple[ToolExecutor, RecordingAudit, FakeApprovals, RecordingNotifier]:
    audit, approvals, notifier = RecordingAudit(), FakeApprovals(), RecordingNotifier()
    executor = ToolExecutor(
        config=config,
        audit=audit,  # type: ignore[arg-type]
        ha=FakeHomeAssistant(),
        approvals=approvals,  # type: ignore[arg-type]
        notifier=notifier_factory or (lambda: notifier),
        registry=build_registry(),
        approval_ttl_seconds=lambda: 120,
        tool_timeout_seconds=lambda: 5,
    )
    return executor, audit, approvals, notifier


async def test_guest_can_echo_but_not_unlock(config: HubConfig) -> None:
    executor, audit, _, _ = make_executor(config)
    guest = resolve_identity(config, "guest")
    assert guest is not None

    out = await executor.call(guest, "demo_echo", {"text": "hi"})
    assert out.status == "ok" and out.data["echo"] == "hi"

    out = await executor.call(guest, "ha_lock_unlock", {"entity_id": "lock.front_door"})
    assert out.status == "denied"
    assert [r.event for r in audit.records] == ["tool_call", "tool_result", "tool_call"]


def test_visible_tools_filter_by_identity(config: HubConfig) -> None:
    executor, _, _, _ = make_executor(config)
    guest = resolve_identity(config, "guest")
    admin = resolve_identity(config, "admin")
    assert guest is not None and admin is not None
    guest_names = {t.mcp_name for t in executor.visible_tools(guest)}
    admin_names = {t.mcp_name for t in executor.visible_tools(admin)}
    assert "ha_lock_unlock" not in guest_names and "demo_echo" in guest_names
    assert "ha_lock_unlock" in admin_names


async def test_voice_r3_needs_same_member_and_executes_once(config: HubConfig) -> None:
    executor, _, _, notifier = make_executor(config)
    voice = resolve_identity(config, "admin-voice")
    spouse = resolve_identity(config, "spouse")
    admin = resolve_identity(config, "admin")
    assert voice is not None and spouse is not None and admin is not None

    out = await executor.call(voice, "ha_lock_unlock", {"entity_id": "lock.front_door"})
    assert out.status == "pending"
    approval_id = uuid.UUID(out.data["approval_id"])
    assert notifier.sent[0][0] == "admin"

    with pytest.raises(ToolError, match="本人"):
        await executor.confirm_approval(spouse, approval_id, uuid.uuid4())

    result = await executor.confirm_approval(admin, approval_id, uuid.uuid4())
    assert result["tool"] == "ha.lock.unlock" and result["result"]["state"] == "unlocked"

    with pytest.raises(ToolError, match="已处理"):
        await executor.confirm_approval(admin, approval_id, uuid.uuid4())


async def test_l3_r3_uses_the_same_confirmation(config: HubConfig) -> None:
    """L3 本人直接调 R3 也先生成待确认项，确认后才执行。"""
    executor, _, _, _ = make_executor(config)
    admin = resolve_identity(config, "admin")
    assert admin is not None

    out = await executor.call(admin, "ha_lock_unlock", {"entity_id": "lock.front_door"})
    assert out.status == "pending"
    approval_id = uuid.UUID(out.data["approval_id"])

    result = await executor.confirm_approval(admin, approval_id, uuid.uuid4())
    assert result["tool"] == "ha.lock.unlock" and result["result"]["state"] == "unlocked"


async def test_notifier_is_read_at_call_time(config: HubConfig) -> None:
    """运行中换 hub.notifier 后，新的待确认通知要发给新对象。"""
    first, second = RecordingNotifier(), RecordingNotifier()
    current = [first]
    executor, _, _, _ = make_executor(config, notifier_factory=lambda: current[0])
    voice = resolve_identity(config, "admin-voice")
    assert voice is not None

    await executor.call(voice, "ha_lock_unlock", {"entity_id": "lock.front_door"})
    assert first.sent

    current[0] = second
    await executor.call(voice, "ha_lock_unlock", {"entity_id": "lock.front_door"})
    assert second.sent
