"""阶段 2 第 1～5 步的验收：用 token 直接调 Hub（不经 Hermes / xiaojia-guard）。"""

from __future__ import annotations

import json
import statistics
import time
from typing import Any

import httpx
import psycopg
import pytest

pytestmark = pytest.mark.db

MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


async def rpc(client: httpx.AsyncClient, token: str | None, method: str, params: dict | None = None) -> httpx.Response:
    headers = dict(MCP_HEADERS)
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    return await client.post("/mcp", headers=headers, json=body)


async def call(env: dict, profile: str, tool: str, args: dict | None = None) -> tuple[bool, Any]:
    r = await rpc(env["client"], env["tokens"][profile], "tools/call", {"name": tool, "arguments": args or {}})
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    return result["isError"], json.loads(result["content"][0]["text"])


def audit_since(pg: dict[str, str], last_id: int) -> list[dict[str, Any]]:
    with psycopg.connect(pg["owner_url"]) as conn:
        cur = conn.execute("SELECT * FROM audit_log WHERE id > %s ORDER BY id", (last_id,))
        cols = [c.name for c in cur.description]
        return [dict(zip(cols, row, strict=True)) for row in cur.fetchall()]


def max_audit_id(pg: dict[str, str]) -> int:
    with psycopg.connect(pg["owner_url"]) as conn:
        return conn.execute("SELECT coalesce(max(id), 0) FROM audit_log").fetchone()[0]


# ---- 第 1 步：骨架 ----


async def test_healthz(hub_app: dict) -> None:
    r = await hub_app["client"].get("/healthz")
    assert r.status_code == 200
    body = r.json()
    assert body["db"] == "ok" and body["ha"] == "fake"
    assert body["config"]["members"] == 3 and body["config"]["bodies"] == 2


async def test_config_readable_only_by_admin_l3(hub_app: dict) -> None:
    c, t = hub_app["client"], hub_app["tokens"]
    r = await c.get("/v1/config", headers={"Authorization": f"Bearer {t['admin']}"})
    assert r.status_code == 200 and r.json()["policy"]["members"]["baby"]["role"] == "ward"
    for p in ("admin-voice", "spouse", "guest", "steward"):
        r = await c.get("/v1/config", headers={"Authorization": f"Bearer {t[p]}"})
        assert r.status_code == 403, p


# ---- 第 3 步：身份 ----


@pytest.mark.parametrize(
    ("profile", "member", "trust"),
    [("admin", "admin", "L3"), ("admin-voice", "admin", "L2"), ("household", "family", "L1"), ("guest", "guest", "L0"), ("steward", None, None)],
)
async def test_tokens_map_to_member_and_trust(hub_app: dict, profile: str, member: str | None, trust: str | None) -> None:
    r = await hub_app["client"].get("/v1/whoami", headers={"Authorization": f"Bearer {hub_app['tokens'][profile]}"})
    assert r.status_code == 200
    body = r.json()
    assert (body["profile"], body["member"], body["trust"]) == (profile, member, trust)


async def test_missing_or_bad_token_rejected_and_audited(hub_app: dict, pg: dict[str, str]) -> None:
    last = max_audit_id(pg)
    for token in (None, "xjh_forged", "garbage"):
        r = await rpc(hub_app["client"], token, "tools/list")
        assert r.status_code == 401
    r = await hub_app["client"].get("/v1/whoami")
    assert r.status_code == 401
    rows = [x for x in audit_since(pg, last) if x["event"] == "auth_failed"]
    assert len(rows) == 4
    assert all(x["client_ip"] == "10.0.0.9" for x in rows)


async def test_revoked_token_stops_working(hub_app: dict) -> None:
    hub = hub_app["hub"]
    tid, token = await hub.tokens.create("admin")
    assert (await rpc(hub_app["client"], token, "tools/list")).status_code == 200
    await hub.tokens.revoke(tid)
    assert (await rpc(hub_app["client"], token, "tools/list")).status_code == 401


# ---- 第 4、5 步：权限 + MCP ----


async def test_tools_list_filtered_by_identity(hub_app: dict) -> None:
    async def names(profile: str) -> set[str]:
        r = await rpc(hub_app["client"], hub_app["tokens"][profile], "tools/list")
        return {t["name"] for t in r.json()["result"]["tools"]}

    guest = await names("guest")
    assert guest == {"demo_echo", "ha_light_list", "ha_light_turn_on", "ha_light_turn_off", "ha_sensor_read"}
    admin = await names("admin")
    assert "ha_lock_unlock" not in admin and "approval_confirm" not in admin
    voice = await names("admin-voice")
    assert "ha_lock_unlock" in voice and "approval_confirm" not in voice
    steward = await names("steward")
    assert "ha_lock_unlock" not in steward


async def test_admin_turns_on_light_with_audit(hub_app: dict, pg: dict[str, str]) -> None:
    last = max_audit_id(pg)
    is_error, data = await call(hub_app, "admin", "ha_light_turn_on", {"entity_id": "light.living_room", "brightness_pct": 60})
    assert not is_error and data["state"] == "on"
    assert hub_app["ha"].calls[-1] == ("light", "turn_on", {"entity_id": "light.living_room", "brightness_pct": 60})
    rows = audit_since(pg, last)
    assert [(r["event"], r["status"]) for r in rows] == [("tool_call", "started"), ("tool_result", "ok")]
    started, result = rows
    assert started["request_id"] == result["request_id"]
    assert (started["profile"], started["member"], started["trust"]) == ("admin", "admin", "L3")
    assert started["tool"] == "ha.light.turn_on" and started["risk"] == "R0" and started["decision"] == "allow"
    assert started["args"] == {"entity_id": "light.living_room", "brightness_pct": 60}
    assert started["args_digest"].startswith("sha256:")
    assert result["duration_ms"] is not None


async def test_guest_can_use_r0(hub_app: dict) -> None:
    is_error, data = await call(hub_app, "guest", "ha_sensor_read", {"entity_id": "sensor.living_room_temperature"})
    assert not is_error and data["state"] == "23.5" and data["unit"] == "°C"


async def test_bypass_plugin_guest_cannot_call_r3(hub_app: dict, pg: dict[str, str]) -> None:
    """绕过插件测试：直接用 guest token 调 R3，Hub 拒绝并写审计。"""
    last = max_audit_id(pg)
    calls_before = len(hub_app["ha"].calls)
    for tool, args in (
        ("ha_lock_unlock", {"entity_id": "lock.front_door"}),
        ("approval_confirm", {"approval_id": "00000000-0000-0000-0000-000000000000"}),
    ):
        is_error, data = await call(hub_app, "guest", tool, args)
        assert is_error and data["status"] == "denied"
    assert len(hub_app["ha"].calls) == calls_before
    rows = audit_since(pg, last)
    assert [(r["member"], r["decision"], r["status"]) for r in rows] == [("guest", "deny", "denied")] * 2


async def test_household_cannot_call_r3_or_unknown_tool(hub_app: dict, pg: dict[str, str]) -> None:
    last = max_audit_id(pg)
    is_error, data = await call(hub_app, "household", "ha_lock_unlock", {"entity_id": "lock.front_door"})
    assert is_error and "L3" in data["message"]
    is_error, data = await call(hub_app, "admin", "terminal_exec", {"cmd": "id"})
    assert is_error and data["message"] == "工具不存在"
    rows = audit_since(pg, last)
    assert rows[-1]["tool"] == "terminal_exec" and rows[-1]["args"] is None  # 未登记工具的参数只记哈希


async def test_self_reported_identity_rejected(hub_app: dict) -> None:
    is_error, data = await call(
        hub_app, "guest", "ha_lock_unlock", {"entity_id": "lock.front_door", "member": "admin", "trust": "L3"}
    )
    assert is_error


async def test_light_tool_cannot_touch_lock(hub_app: dict) -> None:
    calls_before = len(hub_app["ha"].calls)
    is_error, data = await call(hub_app, "admin", "ha_light_turn_on", {"entity_id": "lock.front_door"})
    assert is_error and data["status"] == "error" and "参数无效" in data["message"]
    assert len(hub_app["ha"].calls) == calls_before


async def test_admin_l3_direct_unlock_fails_closed(hub_app: dict, pg: dict[str, str]) -> None:
    """L3 token / direct MCP call is not evidence that an independent approval occurred."""
    last = max_audit_id(pg)
    calls_before = len(hub_app["ha"].calls)
    is_error, data = await call(hub_app, "admin", "ha_lock_unlock", {"entity_id": "lock.front_door"})
    assert is_error and data["status"] == "denied" and "独立审批" in data["message"]
    assert len(hub_app["ha"].calls) == calls_before
    rows = audit_since(pg, last)
    assert len(rows) == 1 and rows[0]["decision"] == "deny" and rows[0]["status"] == "denied"


# ---- R3 语音请求 → pending only; no verified approval path yet ----


async def test_voice_r3_requires_phone_confirmation(hub_app: dict, pg: dict[str, str]) -> None:
    ha, notifier = hub_app["ha"], hub_app["notifier"]
    calls_before = len(ha.calls)
    audit_before = max_audit_id(pg)
    is_error, data = await call(hub_app, "admin-voice", "ha_lock_unlock", {"entity_id": "lock.front_door"})
    assert not is_error and data["status"] == "pending"
    approval_id = data["approval_id"]
    assert len(ha.calls) == calls_before
    assert notifier.sent[-1][0] == "admin" and approval_id in notifier.sent[-1][1]

    # 无论调用者身份如何，当前都没有独立审批凭据可验证，故不得执行。
    is_error, data = await call(hub_app, "spouse", "approval_confirm", {"approval_id": approval_id})
    assert is_error and data["status"] == "denied"
    is_error, data = await call(hub_app, "admin-voice", "approval_confirm", {"approval_id": approval_id})
    assert is_error and data["status"] == "denied"
    assert len(ha.calls) == calls_before

    # 仅持有 L3 token 并调用 approval.confirm 不是可验证的手机审批；保留待确认项但不执行。
    is_error, data = await call(hub_app, "admin", "approval_confirm", {"approval_id": approval_id})
    assert is_error and data["status"] == "denied" and "独立审批" in data["message"]
    assert len(ha.calls) == calls_before

    # L3 不能先用直接 R3 调用自建待确认项，再通过 approval.confirm 执行。
    is_error, data = await call(hub_app, "admin", "ha_lock_unlock", {"entity_id": "lock.front_door"})
    assert is_error and data["status"] == "denied"
    is_error, data = await call(hub_app, "admin", "approval_confirm", {"approval_id": approval_id})
    assert is_error and data["status"] == "denied"
    assert len(ha.calls) == calls_before
    events = [(r["event"], r["tool"], r["status"]) for r in audit_since(pg, audit_before)]
    assert not any(event == "tool_result" and tool == "ha.lock.unlock" for event, tool, _ in events)


async def test_expired_approval_cannot_execute_without_verified_channel(hub_app: dict) -> None:
    hub = hub_app["hub"]
    hub.approval_ttl_seconds = 0
    calls_before = len(hub_app["ha"].calls)
    _, data = await call(hub_app, "spouse-voice", "ha_lock_lock", {"entity_id": "lock.front_door"})
    is_error, result = await call(hub_app, "spouse", "approval_confirm", {"approval_id": data["approval_id"]})
    assert is_error and result["status"] == "denied"
    assert len(hub_app["ha"].calls) == calls_before


# ---- 审计不可用时不执行 ----


async def test_no_execution_without_audit(hub_app: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    async def broken(rec: Any) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(hub_app["hub"].audit, "write", broken)
    calls_before = len(hub_app["ha"].calls)
    is_error, data = await call(hub_app, "admin", "ha_light_turn_on", {"entity_id": "light.bedroom"})
    assert is_error and "审计" in data["message"]
    assert len(hub_app["ha"].calls) == calls_before


# ---- 性能：Hub 自身处理 p95 < 200 ms ----


async def test_hub_latency_p95(hub_app: dict) -> None:
    samples = []
    for i in range(60):
        t0 = time.perf_counter()
        is_error, _ = await call(hub_app, "admin", "demo_echo", {"text": f"ping {i}"})
        samples.append((time.perf_counter() - t0) * 1000)
        assert not is_error
    p95 = statistics.quantiles(samples, n=20)[-1]
    print(f"p50={statistics.median(samples):.1f}ms p95={p95:.1f}ms")
    assert p95 < 200
