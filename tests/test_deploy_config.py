"""生产家庭配置 laoban/ss 必须能被 Hub 加载。"""

from __future__ import annotations

from pathlib import Path

from lingshu_hub.config import load_config

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy" / "laoban-ss"


def test_laoban_ss_config_loads() -> None:
    cfg = load_config(DEPLOY / "policy.yaml", DEPLOY / "bodies.yaml")
    assert set(cfg.policy.members) == {"laoban", "ss"}
    assert cfg.policy.members["laoban"].role == "admin"
    assert cfg.policy.members["ss"].role == "member"
    assert cfg.policy.profiles["laoban"].member == "laoban"
    assert cfg.policy.profiles["laoban"].trust == "L3"
    assert cfg.policy.profiles["ss"].member == "ss"
    assert cfg.policy.profiles["ss"].trust == "L3"
    assert cfg.bodies.bodies == {}
