from __future__ import annotations

from types import SimpleNamespace

import pytest

from xiaojia_hub.app_api import brief
from xiaojia_hub.policy import Identity


@pytest.mark.asyncio
async def test_brief_fetches_weather_once() -> None:
    class CountingWeather:
        calls = 0

        async def list_states(self, domain: str) -> list[dict]:
            self.calls += 1
            assert domain == "weather"
            return [{"state": "sunny", "attributes": {"temperature": 22, "humidity": 40}}]

    class Notifications:
        async def unread_count(self, member_id: str) -> int:
            return 0

    weather = CountingWeather()
    member = SimpleNamespace(name="测试成员")
    hub = SimpleNamespace(
        config=SimpleNamespace(policy=SimpleNamespace(members={"test": member})),
        timezone="Asia/Shanghai",
        ha=weather,
        notifications=Notifications(),
    )
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(hub=hub)))
    identity = Identity(profile="session/app", member="test", role="member", trust="L3")

    result = await brief(request, (identity, None))

    assert result["weather"] == {"condition": "晴", "temperature": 22, "unit": "°C", "humidity": 40}
    assert "今天晴，22°C，湿度 40%。" in result["speech"]
    assert weather.calls == 1