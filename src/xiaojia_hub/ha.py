"""Home Assistant 访问：REST API + 长期令牌。未配置 HA 时用内存里的假 HA。"""

from __future__ import annotations

import copy
from typing import Any, Protocol

import httpx


class HAError(Exception):
    pass


class HomeAssistant(Protocol):
    kind: str

    async def get_state(self, entity_id: str) -> dict[str, Any]: ...
    async def list_states(self, domain: str) -> list[dict[str, Any]]: ...
    async def call_service(self, domain: str, service: str, data: dict[str, Any]) -> None: ...
    async def aclose(self) -> None: ...


class RestHomeAssistant:
    kind = "rest"

    def __init__(self, base_url: str, token: str, timeout: float = 5.0):
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout,
        )

    async def get_state(self, entity_id: str) -> dict[str, Any]:
        r = await self._client.get(f"/api/states/{entity_id}")
        if r.status_code == 404:
            raise HAError(f"实体 {entity_id} 不存在")
        r.raise_for_status()
        return r.json()

    async def list_states(self, domain: str) -> list[dict[str, Any]]:
        r = await self._client.get("/api/states")
        r.raise_for_status()
        return [s for s in r.json() if s["entity_id"].startswith(domain + ".")]

    async def call_service(self, domain: str, service: str, data: dict[str, Any]) -> None:
        r = await self._client.post(f"/api/services/{domain}/{service}", json=data)
        if r.status_code == 400:
            raise HAError(f"HA 拒绝了 {domain}.{service}：{r.text[:200]}")
        r.raise_for_status()

    async def aclose(self) -> None:
        await self._client.aclose()


_FAKE_STATES: dict[str, dict[str, Any]] = {
    "light.living_room": {"state": "off", "attributes": {"friendly_name": "客厅灯"}},
    "light.bedroom": {"state": "off", "attributes": {"friendly_name": "卧室灯"}},
    "sensor.living_room_temperature": {
        "state": "23.5",
        "attributes": {"friendly_name": "客厅温度", "unit_of_measurement": "°C"},
    },
    "lock.front_door": {"state": "locked", "attributes": {"friendly_name": "大门锁"}},
    "weather.home": {
        "state": "partlycloudy",
        "attributes": {"friendly_name": "家", "temperature": 18, "temperature_unit": "°C", "humidity": 55},
    },
}

_FAKE_SERVICES: dict[tuple[str, str], str] = {
    ("light", "turn_on"): "on",
    ("light", "turn_off"): "off",
    ("lock", "lock"): "locked",
    ("lock", "unlock"): "unlocked",
}


class FakeHomeAssistant:
    """开发与测试用；记录每次服务调用，便于断言。"""

    kind = "fake"

    def __init__(self) -> None:
        self.states = {eid: {"entity_id": eid, **copy.deepcopy(s)} for eid, s in _FAKE_STATES.items()}
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def get_state(self, entity_id: str) -> dict[str, Any]:
        if entity_id not in self.states:
            raise HAError(f"实体 {entity_id} 不存在")
        return copy.deepcopy(self.states[entity_id])

    async def list_states(self, domain: str) -> list[dict[str, Any]]:
        return [copy.deepcopy(s) for eid, s in self.states.items() if eid.startswith(domain + ".")]

    async def call_service(self, domain: str, service: str, data: dict[str, Any]) -> None:
        entity_id = data.get("entity_id")
        if entity_id not in self.states:
            raise HAError(f"实体 {entity_id} 不存在")
        new_state = _FAKE_SERVICES.get((domain, service))
        if new_state is None:
            raise HAError(f"不支持的服务 {domain}.{service}")
        self.calls.append((domain, service, dict(data)))
        self.states[entity_id]["state"] = new_state
        if "brightness_pct" in data:
            self.states[entity_id]["attributes"]["brightness_pct"] = data["brightness_pct"]

    async def aclose(self) -> None:
        pass
