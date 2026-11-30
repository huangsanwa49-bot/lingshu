"""身体（智能体分身）子系统：内容目录与 body.* 工具。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from lingshu_hub.body import (
    VOLUME_CEILING_PCT,
    BodyController,
    MqttBodyBridge,
    NullBodyBridge,
    _check_age,
    _require_can_command,
)
from lingshu_hub.config import Body, HubConfig
from lingshu_hub.content import Catalog, load_catalog
from lingshu_hub.errors import ToolError
from lingshu_hub.execution import ToolExecutor
from lingshu_hub.ha import FakeHomeAssistant
from lingshu_hub.policy import Identity, resolve_identity
from lingshu_hub.tools import build_registry

ROOT = Path(__file__).resolve().parents[1]
CATALOG_FILE = ROOT / "config" / "catalog.yaml"


class _Stub:
    async def notify(self, *a: Any, **kw: Any) -> None:
        pass

    async def create(self, *a: Any, **kw: Any) -> None:
        pass

    async def claim(self, *a: Any, **kw: Any) -> None:
        raise AssertionError("不应走到待确认流程")


class RecordingAudit:
    def __init__(self) -> None:
        self.records: list[Any] = []

    async def write(self, rec: Any) -> None:
        self.records.append(rec)


@pytest.fixture
def catalog() -> Catalog:
    return load_catalog(CATALOG_FILE)


def make_executor(config: HubConfig, catalog: Catalog) -> tuple[ToolExecutor, NullBodyBridge]:
    bridge = NullBodyBridge()
    executor = ToolExecutor(
        config=config,
        audit=RecordingAudit(),  # type: ignore[arg-type]
        ha=FakeHomeAssistant(),
        approvals=_Stub(),  # type: ignore[arg-type]
        notifier=lambda: _Stub(),  # type: ignore[arg-type]
        registry=build_registry(),
        approval_ttl_seconds=lambda: 120,
        tool_timeout_seconds=lambda: 5,
        body=BodyController(config, catalog, bridge),
    )
    return executor, bridge


# ---- 内容目录 ----

def test_catalog_loads_启蒙_kinds(catalog: Catalog) -> None:
    kinds = {t.kind for t in catalog.tracks.values()}
    assert {"lullaby", "nursery_rhyme", "poetry", "english", "white_noise", "nature_sound"} <= kinds
    assert all(t in catalog.tracks for p in catalog.programs.values() for t in p.tracks)


def test_catalog_rejects_unknown_program_track() -> None:
    data = {
        "tracks": {"a": {"id": "a", "kind": "lullaby", "title": "A", "file": "a.mp3"}},
        "programs": {"p": {"id": "p", "name": "P", "tracks": ["a", "missing"]}},
    }
    with pytest.raises(ValidationError, match="missing"):
        Catalog.model_validate(data)


def test_missing_catalog_file_yields_empty() -> None:
    assert load_catalog(ROOT / "config" / "does-not-exist.yaml").tracks == {}


# ---- 工具 ----

async def test_list_tracks_and_filter(config: HubConfig, catalog: Catalog) -> None:
    executor, _ = make_executor(config, catalog)
    admin = resolve_identity(config, "admin")
    assert admin is not None
    out = await executor.call(admin, "body_list_tracks", {})
    assert out.status == "ok" and len(out.data["tracks"]) == len(catalog.tracks)
    out = await executor.call(admin, "body_list_tracks", {"kind": "english"})
    assert out.status == "ok" and all(t["kind"] == "english" for t in out.data["tracks"])


async def test_admin_plays_track_and_volume_is_clamped(config: HubConfig, catalog: Catalog) -> None:
    executor, bridge = make_executor(config, catalog)
    admin = resolve_identity(config, "admin")
    assert admin is not None
    out = await executor.call(
        admin, "body_play_track", {"body_id": "nursery-01", "track_id": "poetry-yong-e", "volume_pct": 80}
    )
    assert out.status == "ok" and out.data["track_id"] == "poetry-yong-e"
    body_id, type_, payload = bridge.published[-1]
    assert (body_id, type_) == ("nursery-01", "play_track")
    assert payload["volume_pct"] == VOLUME_CEILING_PCT  # 80 → 60


async def test_play_program_expands_tracks(config: HubConfig, catalog: Catalog) -> None:
    executor, bridge = make_executor(config, catalog)
    admin = resolve_identity(config, "admin")
    assert admin is not None
    out = await executor.call(admin, "body_play_program", {"body_id": "nursery-01", "program_id": "sleep"})
    assert out.status == "ok" and out.data["n_tracks"] == 3
    payload = bridge.published[-1][2]
    assert [t["track_id"] for t in payload["tracks"]] == catalog.programs["sleep"].tracks


async def test_unknown_body_or_track_rejected(config: HubConfig, catalog: Catalog) -> None:
    executor, _ = make_executor(config, catalog)
    admin = resolve_identity(config, "admin")
    assert admin is not None
    out = await executor.call(admin, "body_play_track", {"body_id": "ghost-01", "track_id": "poetry-yong-e"})
    assert out.status == "error" and "未登记" in (out.message or "")
    out = await executor.call(admin, "body_play_track", {"body_id": "nursery-01", "track_id": "nope"})
    assert out.status == "error" and "不在目录" in (out.message or "")


async def test_body_without_capability_rejected(config: HubConfig, catalog: Catalog) -> None:
    executor, _ = make_executor(config, catalog)
    admin = resolve_identity(config, "admin")
    assert admin is not None
    out = await executor.call(admin, "body_play_track", {"body_id": "car-01", "track_id": "poetry-yong-e"})
    assert out.status == "error" and "能力" in (out.message or "")


async def test_white_noise_and_stop(config: HubConfig, catalog: Catalog) -> None:
    executor, bridge = make_executor(config, catalog)
    admin = resolve_identity(config, "admin")
    assert admin is not None
    assert (await executor.call(admin, "body_white_noise", {"body_id": "nursery-01", "on": True})).status == "ok"
    assert bridge.published[-1][2]["on"] is True
    assert (await executor.call(admin, "body_stop", {"body_id": "nursery-01"})).status == "ok"
    assert bridge.published[-1][1] == "stop"


def test_require_can_command_serves() -> None:
    body = Body(name="n", location="l", serves=["admin", "spouse"])
    _require_can_command(Identity("p", "admin", "admin", "L3"), body)
    _require_can_command(Identity("p", "spouse", "member", "L3"), body)
    with pytest.raises(ToolError, match="不服务"):
        _require_can_command(Identity("p", "stranger", "member", "L3"), body)


# ---- 音量/年龄/队列 ----

def test_check_age_rejects_older_content() -> None:
    body = Body(name="n", location="l", child_age_months=2)
    _check_age(body, 2, "曲目")  # 等于月龄：可以
    with pytest.raises(ToolError, match="月龄"):
        _check_age(body, 3, "曲目")
    _check_age(Body(name="n", location="l"), 99, "曲目")  # 未登记月龄：不过滤


async def test_play_track_rejects_content_older_than_child(config: HubConfig) -> None:
    cat = Catalog.model_validate(
        {"tracks": {"old": {"id": "old", "kind": "story", "title": "大孩子故事", "file": "x.mp3", "age_min_months": 6}}}
    )
    executor, _ = make_executor(config, cat)
    admin = resolve_identity(config, "admin")
    assert admin is not None
    out = await executor.call(admin, "body_play_track", {"body_id": "nursery-01", "track_id": "old"})
    assert out.status == "error" and "月龄" in (out.message or "")


async def test_mqtt_bridge_queue_full_raises() -> None:
    bridge = MqttBodyBridge("h", 1883, max_queue=1)
    await bridge.publish("n", "stop", {})
    with pytest.raises(ToolError, match="队列已满"):
        await bridge.publish("n", "stop", {})
    await bridge.aclose()
