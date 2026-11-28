"""权限引擎：输入（身份、工具、参数），输出（允许 / 拒绝 / 需确认）与原因。

纯函数，不读数据库、不做 I/O。身份只来自 token 对应的 profile，
从不信任参数里自报的成员或可信度（方案 3.2、7.2）。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from fnmatch import fnmatchcase
from typing import Any

from .config import PSEUDO_MEMBERS, RISKS, HubConfig, ToolPolicy, Trust

APPROVAL_TOOL = "approval.confirm"
_READ_ACTIONS = frozenset({"read", "recall"})


class Decision(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    CONFIRM = "confirm"  # 语音等低于 L3 的入口发起 R3：生成待确认项，本人在手机上放行


@dataclass(frozen=True)
class Identity:
    profile: str
    member: str | None  # 具体成员 ID，或占位成员 family / guest；系统角色为 None
    role: str  # admin / member / household / guest / system
    trust: Trust | None
    system_role: str | None = None
    body: str | None = None

    @property
    def is_person(self) -> bool:
        """是否为具体的某位家庭成员（而非占位成员或系统角色）。"""
        return self.system_role is None and self.member not in PSEUDO_MEMBERS


@dataclass(frozen=True)
class Verdict:
    decision: Decision
    reason: str
    risk: str | None = None
    tool_policy: ToolPolicy | None = None

    @property
    def allowed(self) -> bool:
        return self.decision is Decision.ALLOW


def resolve_identity(config: HubConfig, profile: str) -> Identity | None:
    p = config.policy.profiles.get(profile)
    if p is None:
        return None
    if p.system_role is not None:
        return Identity(profile, None, "system", None, system_role=p.system_role, body=p.body)
    assert p.member is not None and p.trust is not None
    if p.member in PSEUDO_MEMBERS:
        role = PSEUDO_MEMBERS[p.member]
    else:
        role = config.policy.members[p.member].role
    return Identity(profile, p.member, role, p.trust, body=p.body)


def match_tool(config: HubConfig, tool: str) -> tuple[str, ToolPolicy] | None:
    """精确匹配优先；否则取最长的通配模式。"""
    tools = config.policy.tools
    if tool in tools:
        return tool, tools[tool]
    candidates = [pat for pat in tools if "*" in pat and fnmatchcase(tool, pat)]
    if not candidates:
        return None
    pat = max(candidates, key=len)
    return pat, tools[pat]


def _level(x: str) -> int:
    return int(x[1:])


def _deny(reason: str, tp: ToolPolicy | None = None) -> Verdict:
    return Verdict(Decision.DENY, reason, tp.risk if tp else None, tp)


def guarded_wards(config: HubConfig, member: str | None) -> list[str]:
    return [
        wid
        for wid, w in config.policy.members.items()
        if w.role == "ward" and member is not None and member in w.guardians
    ]


def evaluate(config: HubConfig, identity: Identity, tool: str, args: dict[str, Any]) -> Verdict:
    matched = match_tool(config, tool)
    if matched is None:
        return _deny(f"工具 {tool} 未登记风险等级，默认拒绝")
    _, tp = matched
    if tp.risk not in RISKS:  # 防御：配置模型已限制取值
        return _deny("风险等级无效", tp)

    # 身体：profile 固定在某个身体上时，该身体须服务这位成员
    if identity.body is not None:
        body = config.bodies.bodies.get(identity.body)
        if body is None:
            return _deny(f"身体 {identity.body} 未登记", tp)
        if identity.is_person and identity.member not in body.serves:
            return _deny(f"身体 {identity.body} 不服务成员 {identity.member}", tp)

    if identity.system_role is not None:
        return _evaluate_system_role(config, identity, tool, tp)

    if identity.role == "ward":
        return _deny("监护对象没有主动权限", tp)
    if identity.role == "guest" and tp.risk != "R0":
        return _deny("访客只能使用 R0 工具", tp)
    if tp.roles is not None and identity.role not in tp.roles:
        return _deny(f"工具 {tool} 仅限角色 {tp.roles}", tp)

    if tp.guardians_only:
        if not identity.is_person:
            return _deny("仅监护人本人可用", tp)
        wards = guarded_wards(config, identity.member)
        child_id = args.get("child_id")
        if child_id is not None:
            if child_id not in wards:
                return _deny(f"{identity.member} 不是 {child_id} 的监护人", tp)
        elif not wards:
            return _deny(f"{identity.member} 不是任何孩子的监护人", tp)

    if tp.owner_only:
        if not identity.is_person:
            return _deny("仅成员本人可用", tp)
        owner = args.get("owner")
        if owner is not None and owner != identity.member:
            return _deny("只能操作本人的数据", tp)

    assert identity.trust is not None

    # 目前 Hub 无法验证 Hermes/Feishu 的独立审批凭据。L3 token 本身
    # 不能证明用户点击过审批；approval.confirm 也不能自我证明其授权。
    if tool == APPROVAL_TOOL:
        return _deny("Hub 尚无可验证的独立审批凭据，拒绝放行 R3", tp)

    required = config.policy.trust_requirements[tp.risk]
    if _level(identity.trust) < _level(required):
        if (
            tp.risk == "R3"
            and tp.confirm
            and identity.is_person
            and _level(identity.trust) >= 2
        ):
            return Verdict(Decision.CONFIRM, f"{tp.risk} 已登记待确认；Hub 尚不能验证审批，暂不执行", tp.risk, tp)
        return _deny(f"{tp.risk} 需要可信度 {required}，当前 {identity.trust}", tp)

    if tp.risk == "R3" and tp.confirm:
        return _deny("Hub 尚无可验证的独立审批凭据，拒绝执行 R3", tp)
    return Verdict(Decision.ALLOW, "符合权限", tp.risk, tp)


def _evaluate_system_role(config: HubConfig, identity: Identity, tool: str, tp: ToolPolicy) -> Verdict:
    assert identity.system_role is not None
    sr = config.policy.system_roles[identity.system_role]
    for d in sr.deny:
        if d in RISKS:
            if tp.risk == d:
                return _deny(f"系统角色 {identity.system_role} 不能执行 {d}", tp)
        elif fnmatchcase(tool, d):
            return _deny(f"系统角色 {identity.system_role} 不能使用 {tool}", tp)
    if tp.risk == "R0":
        return Verdict(Decision.ALLOW, "R0 公共工具", tp.risk, tp)
    if tool == "notify" and sr.can_notify:
        return Verdict(Decision.ALLOW, "管家可发通知", tp.risk, tp)
    namespace, _, action = tool.partition(".")
    if namespace in sr.can_read and action in _READ_ACTIONS:
        return Verdict(Decision.ALLOW, f"可读 {namespace}", tp.risk, tp)
    return _deny(f"系统角色 {identity.system_role} 无权使用 {tool}", tp)
