"""育儿记录（child.record/child.read）与通知（notify）工具。"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

import pytest

from lingshu_hub.child import ChildRecord, ReadArgs, RecordArgs, _read, _record
from lingshu_hub.config import HubConfig
from lingshu_hub.errors import ToolError
from lingshu_hub.execution import ToolExecutor
from lingshu_hub.ha import FakeHomeAssistant
from lingshu_hub.policy import resolve_identity
from lingshu_hub.tools import NotifyArgs, _notify, build_registry
from lingshu_hub.toolspec import ToolContext


class FakeChildStore:
    def __init__(self) -> None:
        self.recorded: list[tuple[str, str, str | None, dict[str, Any] | None, str]] = []
        self.rows: list[ChildRecord] = []

    async def record(self, child_id: str, kind: str, *, note: str | None = None, meta: dict | None = None, recorded_by: str) -> int:
        self.recorded.append((child_id, kind, note, meta, recorded_by))
        return 1

    async def list(self, child_id: str, *, kind: str | None = None, limit: int = 100) -> list[ChildRecord]:
        return self.rows


class RecordingNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []

    async def notify(self, member: str, text: str, *, kind: str = "info", title: str | None = None) -> None:
        self.sent.append((member, text, kind))


class RecordingAudit:
    def __init__(self) -> None:
        self.records: list[Any] = []

    async def write(self, rec: Any) -> None:
        self.records.append(rec)


class _Stub:
    async def notify(self, *a: Any, **k: Any) -> None:
        pass

    async def create(self, *a: Any, **k: Any) -> None:
        pass

    async def claim(self, *a: Any, **k: Any) -> None:
        raise AssertionError


def make_ctx(config: HubConfig, *, child: Any = None, notifier: Any = None) -> ToolContext:
    identity = resolve_identity(config, "admin")
    assert identity is not None
    return ToolContext(
        identity=identity, request_id=uuid.uuid4(), ha=FakeHomeAssistant(), config=config, notifier=notifier, child=child
    )


def make_executor(config: HubConfig, child_store: Any, notifier: Any) -> ToolExecutor:
    return ToolExecutor(
        config=config,
        audit=RecordingAudit(),  # type: ignore[arg-type]
        ha=FakeHomeAssistant(),
        approvals=_Stub(),  # type: ignore[arg-type]
        notifier=lambda: notifier,
        registry=build_registry(),
        approval_ttl_seconds=lambda: 120,
        tool_timeout_seconds=lambda: 5,
        child=child_store,
    )


async def test_child_record_handler(config: HubConfig) -> None:
    store = FakeChildStore()
    out = await _record(make_ctx(config, child=store), RecordArgs(child_id="baby", kind="cry", meta={"confidence": 0.9}))
    assert out["child_id"] == "baby" and out["kind"] == "cry"
    assert store.recorded[-1][:2] == ("baby", "cry")
    assert store.recorded[-1][4] == "admin"  # recorded_by = 调用 profile 的成员


async def test_child_read_handler(config: HubConfig) -> None:
    store = FakeChildStore()
    store.rows = [ChildRecord(1, "baby", "cry", None, {"confidence": 0.9}, "admin", datetime.now(timezone.utc))]
    out = await _read(make_ctx(config, child=store), ReadArgs(child_id="baby"))
    assert len(out["records"]) == 1 and out["records"][0]["kind"] == "cry"


async def test_notify_handler_and_member_validation(config: HubConfig) -> None:
    notifier = RecordingNotifier()
    ctx = make_ctx(config, notifier=notifier)
    out = await _notify(ctx, NotifyArgs(member="spouse", text="hi", kind="alert"))
    assert out["sent"] is True and notifier.sent[-1][:2] == ("spouse", "hi")
    with pytest.raises(ToolError, match="不存在"):
        await _notify(ctx, NotifyArgs(member="nobody", text="x"))


async def test_child_record_guardians_only(config: HubConfig) -> None:
    store = FakeChildStore()
    ex = make_executor(config, store, RecordingNotifier())
    household = resolve_identity(config, "household")
    assert household is not None
    out = await ex.call(household, "child_record", {"child_id": "baby", "kind": "cry"})
    assert out.status == "denied" and "监护人" in (out.message or "")
    assert store.recorded == []
    admin = resolve_identity(config, "admin")
    assert admin is not None
    out = await ex.call(admin, "child_record", {"child_id": "baby", "kind": "cry"})
    assert out.status == "ok" and store.recorded


async def test_child_read_requires_guardian_too(config: HubConfig) -> None:
    ex = make_executor(config, FakeChildStore(), RecordingNotifier())
    guest = resolve_identity(config, "guest")
    assert guest is not None
    out = await ex.call(guest, "child_read", {"child_id": "baby"})
    assert out.status == "denied"
