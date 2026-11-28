from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from lingshu_hub.config import HubConfig, Policy, load_config, load_yaml

from .conftest import BODIES_FILE, POLICY_FILE


def test_appendix_config_loads(config: HubConfig) -> None:
    p = config.policy
    assert p.members["baby"].guardians == ["admin", "spouse"]
    assert p.trust_requirements == {"R0": "L0", "R1": "L1", "R2": "L2", "R3": "L3"}
    assert p.profiles["steward"].system_role == "steward"
    assert set(config.bodies.bodies) == {"nursery-01", "car-01"}


def test_yaml_on_key_is_not_boolean(config: HubConfig) -> None:
    reflex = config.bodies.bodies["nursery-01"].local_reflexes[0]
    assert reflex == {"on": "cry_detected", "do": "play_lullaby"}


def _policy_dict() -> dict:
    return load_yaml(POLICY_FILE)


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda d: d["members"]["baby"].update(guardians=["nobody"]), "监护人"),
        (lambda d: d["profiles"].update(x={"member": "nobody", "trust": "L3"}), "未定义"),
        (lambda d: d["profiles"].update(x={"member": "admin"}), "trust"),
        (lambda d: d["profiles"].update(x={"member": "baby", "trust": "L3"}), "监护对象"),
        (lambda d: d["trust_requirements"].pop("R3"), "R3"),
        (lambda d: d["tools"].update(bad={"risk": "R9"}), "risk"),
        (lambda d: d["tools"]["demo.echo"].update(unknown_flag=True), "unknown_flag"),
    ],
)
def test_invalid_policy_rejected(mutate, message: str) -> None:  # type: ignore[no-untyped-def]
    d = _policy_dict()
    mutate(d)
    with pytest.raises(ValidationError, match=message):
        Policy.model_validate(d)


def test_body_serving_unknown_member_rejected(tmp_path: Path) -> None:
    bodies = tmp_path / "bodies.yaml"
    bodies.write_text("bodies:\n  x:\n    name: x\n    location: y\n    serves: [ghost]\n", encoding="utf-8")
    with pytest.raises(ValidationError, match="ghost"):
        load_config(POLICY_FILE, bodies)


def test_real_bodies_file_parses() -> None:
    assert load_config(POLICY_FILE, BODIES_FILE).bodies.bodies["car-01"].network == "4g"


def test_every_registered_tool_has_policy_rule(config: HubConfig) -> None:
    from lingshu_hub.policy import match_tool
    from lingshu_hub.tools import TOOLS

    missing = [t.name for t in TOOLS if match_tool(config, t.name) is None]
    assert missing == []
