"""阶段 2 第 1～5 步的验收：用 token 直接调 Hub（不经 Hermes / lingshu-guard）。"""

from __future__ import annotations

import json
import statistics
import time
from typing import Any

import httpx
import psycopg
import pytest

from .conftest import Accounts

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


async def test_unknown_path_is_404_without_audit(hub_app: dict, pg: dict[str, str]) -> None:
    last = max_audit_id(pg)
    r = await hub_app["client"].get("/not-a-route")
    assert r.status_code == 404
    assert audit_since(pg, last) == []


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
    for token in (None, "lsh_forged", "garbage"):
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
    assert guest == {
        "demo_echo",
        "ha_light_list",
        "ha_light_turn_on",
        "ha_light_turn_off",
        "ha_sensor_read",
        "body_list_tracks",
        "body_list_programs",
        "body_stop",
    }
    admin = await names("admin")
    assert "ha_lock_unlock" in admin
    assert "approval_confirm" not in admin
    voice = await names("admin-voice")
    assert "ha_lock_unlock" in voice
    assert "approval_confirm" not in voice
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


async def test_admin_l3_unlock_also_needs_confirmation(hub_app: dict, accounts: Accounts) -> None:
    """L3 本人直接开锁也不再一步执行：先生成待确认项，本人在 App 确认后才开门。"""
    await accounts.create("admin", "dad")
    app = await accounts.session("dad", client="app")

    is_error, data = await call(hub_app, "admin", "ha_lock_unlock", {"entity_id": "lock.front_door"})
    assert not is_error and data["status"] == "pending"
    assert hub_app["ha"].calls == []

    r = await accounts.client.post(f"/v1/app/approvals/{data['approval_id']}/confirm", headers=app)
    assert r.status_code == 200, r.text
    assert r.json()["result"]["state"] == "unlocked"


# ---- R3 语音发起 → 手机确认 ----


async def test_voice_r3_requires_phone_confirmation(hub_app: dict, pg: dict[str, str], accounts: Accounts) -> None:
    ha, notifier = hub_app["ha"], hub_app["notifier"]
    await accounts.create("admin", "dad")
    await accounts.create("spouse", "mom")
    admin_app = await accounts.session("dad", client="app")
    spouse_app = await accounts.session("mom", client="app")

    calls_before = len(ha.calls)
    is_error, data = await call(hub_app, "admin-voice", "ha_lock_unlock", {"entity_id": "lock.front_door"})
    assert not is_error and data["status"] == "pending"
    approval_id = data["approval_id"]
    assert len(ha.calls) == calls_before
    assert notifier.sent[-1][0] == "admin" and approval_id in notifier.sent[-1][1]

    # 别人不能放行；MCP 已经不再提供确认工具，只有本人 App 会话可以
    r = await accounts.client.post(f"/v1/app/approvals/{approval_id}/confirm", headers=spouse_app)
    assert r.status_code == 400 and "本人" in r.json()["detail"]
    is_error, data = await call(hub_app, "admin-voice", "approval_confirm", {"approval_id": approval_id})
    assert is_error and data["message"] == "工具不存在"
    assert len(ha.calls) == calls_before

    last = max_audit_id(pg)
    r = await accounts.client.post(f"/v1/app/approvals/{approval_id}/confirm", headers=admin_app)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["tool"] == "ha.lock.unlock" and body["result"]["state"] == "unlocked"
    assert ha.calls[-1] == ("lock", "unlock", {"entity_id": "lock.front_door"})
    events = [(row["event"], row["tool"], row["status"]) for row in audit_since(pg, last)]
    assert ("approval_executed", "ha.lock.unlock", "started") in events
    assert ("tool_result", "ha.lock.unlock", "ok") in events

    # 只能放行一次
    r = await accounts.client.post(f"/v1/app/approvals/{approval_id}/confirm", headers=admin_app)
    assert r.status_code == 400 and "已处理" in r.json()["detail"]


async def test_expired_approval_rejected(hub_app: dict, accounts: Accounts) -> None:
    await accounts.create("spouse", "mom")
    app = await accounts.session("mom", client="app")
    hub_app["hub"].approval_ttl_seconds = 0
    _, data = await call(hub_app, "spouse-voice", "ha_lock_unlock", {"entity_id": "lock.front_door"})
    r = await accounts.client.post(f"/v1/app/approvals/{data['approval_id']}/confirm", headers=app)
    assert r.status_code == 400 and "过期" in r.json()["detail"]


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
