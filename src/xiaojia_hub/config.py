"""加载并校验权限配置（附录 B）与身体注册表（附录 C）。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

Risk = Literal["R0", "R1", "R2", "R3"]
Trust = Literal["L0", "L1", "L2", "L3"]
MemberRole = Literal["admin", "member", "ward"]

RISKS: tuple[Risk, ...] = ("R0", "R1", "R2", "R3")

# 不是具体个人的占位成员：household profile 用 family，guest profile 用 guest。
PSEUDO_MEMBERS: dict[str, str] = {"family": "household", "guest": "guest"}


class _YamlLoader(yaml.SafeLoader):
    """只把 true/false 当布尔值。PyYAML 默认按 YAML 1.1 把 on/off/yes/no 也转成布尔，
    附录 C 的 `on: cry_detected` 会变成键 True。"""


_YamlLoader.yaml_implicit_resolvers = {
    ch: [(tag, rx) for tag, rx in resolvers if tag != "tag:yaml.org,2002:bool"]
    for ch, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_YamlLoader.add_implicit_resolver(
    "tag:yaml.org,2002:bool", re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"), list("tTfF")
)


def load_yaml(path: Path) -> Any:
    with path.open(encoding="utf-8") as f:
        return yaml.load(f, Loader=_YamlLoader)  # noqa: S506 - SafeLoader 子类


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Member(_Strict):
    name: str
    role: MemberRole
    im: dict[str, str] = Field(default_factory=dict)
    guardians: list[str] = Field(default_factory=list)


class SystemRole(_Strict):
    can_read: list[str] = Field(default_factory=list)
    can_notify: bool = False
    # R0~R3 表示禁止的风险等级；其余条目是工具名的通配模式，如 "memory.*"
    deny: list[str] = Field(default_factory=list)


class ToolPolicy(_Strict):
    risk: Risk
    guardians_only: bool = False
    owner_only: bool = False
    roles: list[str] | None = None
    confirm: bool = False
    redact_args: bool = False  # 强制审计只记参数哈希（R2 默认如此）


class ProfileMapping(_Strict):
    member: str | None = None
    trust: Trust | None = None
    system_role: str | None = None
    body: str | None = None  # 该 profile 固定对应的身体（语音终端等），可空

    @model_validator(mode="after")
    def _one_kind(self) -> ProfileMapping:
        if self.system_role is not None:
            if self.member is not None or self.trust is not None:
                raise ValueError("system_role profile 不能同时指定 member/trust")
        elif self.member is None or self.trust is None:
            raise ValueError("profile 必须同时指定 member 与 trust，或只指定 system_role")
        return self


class Policy(_Strict):
    members: dict[str, Member]
    system_roles: dict[str, SystemRole] = Field(default_factory=dict)
    tools: dict[str, ToolPolicy]
    trust_requirements: dict[Risk, Trust]
    profiles: dict[str, ProfileMapping]

    @model_validator(mode="after")
    def _cross_refs(self) -> Policy:
        errors: list[str] = []
        for mid in self.members:
            if mid in PSEUDO_MEMBERS:
                errors.append(f"成员 ID {mid!r} 为保留的占位成员名")
        for mid, m in self.members.items():
            if m.role == "ward":
                if not m.guardians:
                    errors.append(f"监护对象 {mid} 没有监护人")
                for g in m.guardians:
                    gm = self.members.get(g)
                    if gm is None or gm.role == "ward":
                        errors.append(f"{mid} 的监护人 {g} 不是成年成员")
            elif m.guardians:
                errors.append(f"只有 ward 可以有 guardians（{mid}）")
        missing = [r for r in RISKS if r not in self.trust_requirements]
        if missing:
            errors.append(f"trust_requirements 缺少 {missing}")
        for pname, p in self.profiles.items():
            if p.system_role is not None:
                if p.system_role not in self.system_roles:
                    errors.append(f"profile {pname} 的 system_role {p.system_role} 未定义")
            elif p.member not in self.members and p.member not in PSEUDO_MEMBERS:
                errors.append(f"profile {pname} 的成员 {p.member} 未定义")
            elif p.member in self.members and self.members[p.member].role == "ward":
                errors.append(f"profile {pname} 不能映射到监护对象 {p.member}")
        if errors:
            raise ValueError("; ".join(errors))
        return self


class Body(_Strict):
    name: str
    location: str
    hardware: str | None = None
    capabilities: list[str] = Field(default_factory=list)
    sensors: list[str] = Field(default_factory=list)
    linked: list[str] = Field(default_factory=list)
    serves: list[str] = Field(default_factory=list)
    local_reflexes: list[dict[str, Any]] = Field(default_factory=list)
    network: str | None = None
    mqtt_user: str | None = None


class BodyRegistry(_Strict):
    bodies: dict[str, Body] = Field(default_factory=dict)


class HubConfig(_Strict):
    policy: Policy
    bodies: BodyRegistry

    @model_validator(mode="after")
    def _cross_refs(self) -> HubConfig:
        errors: list[str] = []
        for bid, b in self.bodies.bodies.items():
            for m in b.serves:
                if m not in self.policy.members:
                    errors.append(f"身体 {bid} 服务的成员 {m} 未定义")
        for pname, p in self.policy.profiles.items():
            if p.body is not None and p.body not in self.bodies.bodies:
                errors.append(f"profile {pname} 的身体 {p.body} 未登记")
        if errors:
            raise ValueError("; ".join(errors))
        return self


def load_config(policy_file: Path, bodies_file: Path) -> HubConfig:
    return HubConfig(
        policy=Policy.model_validate(load_yaml(policy_file)),
        bodies=BodyRegistry.model_validate(load_yaml(bodies_file) or {}),
    )
