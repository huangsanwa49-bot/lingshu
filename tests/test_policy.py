"""权限引擎（纯函数）：人 × 身体 × 工具 × 风险等级。"""

from __future__ import annotations

import pytest

from lingshu_hub.config import HubConfig
from lingshu_hub.policy import Decision, Identity, evaluate, match_tool, resolve_identity


def ident(config: HubConfig, profile: str) -> Identity:
    i = resolve_identity(config, profile)
    assert i is not None
    return i


def decide(config: HubConfig, profile: str, tool: str, args: dict | None = None) -> Decision:
    return evaluate(config, ident(config, profile), tool, args or {}).decision


A, D, C = Decision.ALLOW, Decision.DENY, Decision.CONFIRM


def test_resolve_identity(config: HubConfig) -> None:
    assert ident(config, "admin") == Identity("admin", "admin", "admin", "L3")
    assert ident(config, "spouse-voice") == Identity("spouse-voice", "spouse", "member", "L2")
    assert ident(config, "household").role == "household"
    assert ident(config, "guest").role == "guest"
    s = ident(config, "steward")
    assert s.system_role == "steward" and s.member is None
    assert resolve_identity(config, "nobody") is None


def test_match_tool_prefers_exact_then_longest_pattern(config: HubConfig) -> None:
    assert match_tool(config, "ha.light.turn_on")[0] == "ha.light.*"
    assert match_tool(config, "child.read")[0] == "child.read"
    assert match_tool(config, "ha.lock.unlock")[1].risk == "R3"
    assert match_tool(config, "unknown.tool") is None


@pytest.mark.parametrize(
    ("profile", "tool", "args", "expected"),
    [
        # 未登记的工具一律拒绝
        ("admin", "shell.exec", {}, D),
        # R0：所有人
        ("guest", "ha.light.turn_on", {}, A),
        ("household", "ha.light.turn_on", {}, A),
        ("steward", "ha.light.turn_on", {}, A),
        # R1：L1 及以上家庭成员；访客不行
        ("household", "family.recall", {}, A),
        ("guest", "family.recall", {}, D),
        ("guest", "notify", {}, D),
        # guardians_only：只有监护人本人
        ("admin", "child.read", {"child_id": "baby"}, A),
        ("spouse-voice", "child.read", {"child_id": "baby"}, A),
        ("admin", "child.read", {}, A),
        ("admin", "child.read", {"child_id": "someone_else"}, D),
        ("household", "child.read", {}, D),
        ("guest", "child.read", {}, D),
        # R2 + owner_only：L2 本人；L1 与占位成员不行；不能代别人写
        ("admin-voice", "family.share", {}, A),
        ("admin", "family.share", {"owner": "admin"}, A),
        ("admin", "family.share", {"owner": "spouse"}, D),
        ("household", "family.share", {}, D),
        # R3 带 confirm：L3 本人也要手机确认；L2 本人同样需确认；L1/L0 拒绝
        ("admin", "ha.lock.unlock", {}, C),
        ("spouse", "ha.lock.unlock", {}, C),
        ("admin-voice", "ha.lock.unlock", {}, C),
        ("household", "ha.lock.unlock", {}, D),
        ("guest", "ha.lock.unlock", {}, D),
        # 锁门是安全方向：R1，家庭成员直接可用，访客不行
        ("admin", "ha.lock.lock", {}, A),
        ("admin-voice", "ha.lock.lock", {}, A),
        ("household", "ha.lock.lock", {}, A),
        ("guest", "ha.lock.lock", {}, D),
        # roles：system.config 仅管理员
        ("admin", "system.config.update", {}, C),
        ("spouse", "system.config.update", {}, D),
        ("admin-voice", "system.config.update", {}, C),
        ("spouse-voice", "system.config.update", {}, D),
        # 管家：可读孩子档案、可通知；不能 R3、不能碰个人与定向共享记忆、不能写孩子档案
        ("steward", "child.read", {"child_id": "baby"}, A),
        ("steward", "notify", {}, A),
        ("steward", "child.record", {}, D),
        ("steward", "family.recall", {}, D),
        ("steward", "memory.share", {}, D),
        ("steward", "ha.lock.unlock", {}, D),
    ],
)
def test_matrix(config: HubConfig, profile: str, tool: str, args: dict, expected: Decision) -> None:
    v = evaluate(config, ident(config, profile), tool, args)
    assert v.decision is expected, v.reason


def test_self_reported_identity_in_args_is_ignored(config: HubConfig) -> None:
    """参数里自报的成员或可信度不影响判定。"""
    args = {"member": "admin", "trust": "L3", "profile": "admin", "role": "admin"}
    assert decide(config, "guest", "ha.lock.unlock", args) is D
    assert decide(config, "household", "family.share", args) is D


def test_body_must_serve_member(config: HubConfig) -> None:
    base = ident(config, "admin-voice")
    car = Identity(base.profile, base.member, base.role, base.trust, body="car-01")
    assert evaluate(config, car, "ha.light.turn_on", {}).decision is A
    stranger = Identity("x", "admin", "admin", "L2", body="nowhere")
    assert evaluate(config, stranger, "ha.light.turn_on", {}).decision is D


def test_ward_has_no_active_rights(config: HubConfig) -> None:
    baby = Identity("baby", "baby", "ward", "L3")
    assert evaluate(config, baby, "ha.light.turn_on", {}).decision is D


def test_verdict_carries_risk_and_reason(config: HubConfig) -> None:
    v = evaluate(config, ident(config, "guest"), "ha.lock.unlock", {})
    assert v.risk == "R3" and "访客" in v.reason
