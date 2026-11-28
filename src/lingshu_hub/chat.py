"""家庭 App 的对话后端。lingshu不含对话循环：消息按登录的家人转给对应的 Hermes profile。

Hermes 部署前用 MockChatBackend 联调界面。对话内容不写进lingshu的数据库与审计（个人内容，R2）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol
from zoneinfo import ZoneInfo

import httpx

from .config import HubConfig
from .ha import HAError, HomeAssistant


class ChatError(Exception):
    pass


@dataclass(frozen=True)
class ChatTurn:
    role: str  # user / assistant
    content: str


class ChatBackend(Protocol):
    kind: str

    async def reply(self, *, profile: str, member: str, conversation_id: str, turns: list[ChatTurn]) -> str: ...
    async def aclose(self) -> None: ...


def chat_profile_for(config: HubConfig, member: str) -> str | None:
    """登录会话是本人 L3，对应该成员的 L3 profile（如 admin、spouse）。"""
    for name, p in config.policy.profiles.items():
        if p.member == member and p.trust == "L3":
            return name
    return None


class HermesChatBackend:
    """Hermes api_server 的 OpenAI 兼容接口，按 /p/<profile>/ 进入指定 profile（方案 2、3.6）。

    路径、鉴权方式与会话保持方式为待实测项（阶段 2 部署时以所装版本的文档为准）。
    """

    kind = "hermes"

    def __init__(self, base_url: str, api_key: str | None, timeout: float = 60.0):
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._client = httpx.AsyncClient(base_url=base_url.rstrip("/"), headers=headers, timeout=timeout, trust_env=False)

    async def reply(self, *, profile: str, member: str, conversation_id: str, turns: list[ChatTurn]) -> str:
        body = {
            "model": profile,
            "messages": [{"role": t.role, "content": t.content} for t in turns],
            "user": conversation_id,
        }
        try:
            r = await self._client.post(f"/p/{profile}/v1/chat/completions", json=body)
        except httpx.TimeoutException as e:
            raise ChatError("benbentongxue 思考太久了，请稍后再试") from e
        except httpx.HTTPError as e:
            raise ChatError("暂时连不上 benbentongxue 的对话服务") from e
        if r.status_code != 200:
            raise ChatError(f"对话服务返回 {r.status_code}")
        try:
            return str(r.json()["choices"][0]["message"]["content"]).strip()
        except (KeyError, IndexError, TypeError, ValueError) as e:
            raise ChatError("对话服务的回复格式无法识别") from e

    async def aclose(self) -> None:
        await self._client.aclose()


class MockChatBackend:
    """Hermes 部署前的模拟回复：能打招呼、报时、报天气，其余原样确认收到。"""

    kind = "mock"

    def __init__(self, config: HubConfig, ha: HomeAssistant, tz: ZoneInfo):
        self._config = config
        self._ha = ha
        self._tz = tz

    async def reply(self, *, profile: str, member: str, conversation_id: str, turns: list[ChatTurn]) -> str:
        text = turns[-1].content.strip()
        m = self._config.policy.members.get(member)
        name = m.name if m else member
        now = datetime.now(self._tz)
        if re.search(r"你好|您好|hi|hello|在吗", text, re.I):
            return f"{name}，{period_greeting(now.hour)}！我是 benbentongxue，有什么可以帮你？"
        if re.search(r"几点|时间|日期|今天几号|星期", text):
            week = "一二三四五六日"[now.weekday()]
            return f"现在是 {now:%Y 年 %m 月 %d 日} 星期{week} {now:%H:%M}。"
        if "天气" in text or "温度" in text:
            w = await weather_summary(self._ha)
            return f"{w}。" if w else "我还没接上天气数据（Home Assistant 里没有 weather 实体）。"
        return f"（模拟回复）收到：「{text[:200]}」。等 Hermes 接入后，我就能真正回答你了。"

    async def aclose(self) -> None:
        pass


# ---- 问候与天气（也用于 App 的播报） ----

_CONDITIONS = {
    "sunny": "晴", "clear-night": "晴", "partlycloudy": "多云", "cloudy": "阴", "rainy": "雨", "pouring": "大雨",
    "lightning": "雷电", "lightning-rainy": "雷阵雨", "snowy": "雪", "snowy-rainy": "雨夹雪", "fog": "雾",
    "windy": "大风", "windy-variant": "大风", "hail": "冰雹", "exceptional": "异常天气",
}  # fmt: skip

_CARE = {
    "morning": ["记得吃早饭。", "今天也慢慢来，别着急。", "出门前看看有没有带齐东西。"],
    "noon": ["中午记得休息一会儿。", "午饭吃了吗？", "下午还长，补充点水分。"],
    "afternoon": ["坐久了起来活动一下。", "喝口水，歇一歇眼睛。", "下午茶时间，放松一下。"],
    "evening": ["今天辛苦了。", "晚饭别吃太晚。", "早点休息，明天见。"],
    "night": ["夜深了，早点睡。", "别熬夜，身体要紧。", "放下手机，休息吧。"],
}


def period(hour: int) -> str:
    if 5 <= hour < 11:
        return "morning"
    if 11 <= hour < 13:
        return "noon"
    if 13 <= hour < 18:
        return "afternoon"
    if 18 <= hour < 23:
        return "evening"
    return "night"


def period_greeting(hour: int) -> str:
    return {"morning": "早上好", "noon": "中午好", "afternoon": "下午好", "evening": "晚上好", "night": "夜深了"}[period(hour)]


def care_line(now: datetime, member: str) -> str:
    """同一小时内对同一个人说同一句，不至于每次刷新都换。"""
    lines = _CARE[period(now.hour)]
    return lines[(now.toordinal() * 24 + now.hour + sum(map(ord, member))) % len(lines)]


async def weather_summary(ha: HomeAssistant) -> str | None:
    return weather_summary_from_data(await weather_data(ha))


def weather_summary_from_data(weather: dict[str, Any] | None) -> str | None:
    if not weather:
        return None
    parts = [weather.get("condition")]
    if weather.get("temperature") is not None:
        parts.append(f"{weather['temperature']}{weather.get('unit', '°C')}")
    if weather.get("humidity") is not None:
        parts.append(f"湿度 {weather['humidity']}%")
    return "今天" + "，".join(str(part) for part in parts if part)


async def weather_data(ha: HomeAssistant) -> dict | None:
    try:
        states = await ha.list_states("weather")
    except (HAError, httpx.HTTPError):
        return None
    if not states:
        return None
    s = states[0]
    attrs = s.get("attributes", {})
    return {
        "condition": _CONDITIONS.get(s.get("state", ""), s.get("state", "")),
        "temperature": attrs.get("temperature"),
        "unit": attrs.get("temperature_unit", "°C"),
        "humidity": attrs.get("humidity"),
    }
