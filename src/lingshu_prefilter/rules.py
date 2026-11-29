"""事件预筛规则引擎：把身体事件归成结构化动作（记录 / 通知）。

纯逻辑、不碰网络与数据库；时间用可注入的 clock，便于单测。
MVP 规则（阈值可配）：
- cry_detected：每次都记育儿记录；窗口内达到阈值判定「持续哭闹」→ 通知监护人（带冷却）。
- babble_detected：记记录，不通知。
- finished：记播放记录。
- error：记错误记录。
"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class RecordAction:
    child_id: str
    kind: str
    note: str | None = None
    meta: dict[str, Any] | None = None


@dataclass(frozen=True)
class NotifyAction:
    member: str
    text: str
    kind: str = "alert"
    title: str | None = None


Action = RecordAction | NotifyAction

Clock = Callable[[], float]


class RuleEngine:
    def __init__(
        self,
        *,
        child_id: str = "baby",
        notify_members: list[str] | None = None,
        cry_sustain_count: int = 3,
        cry_sustain_window_s: float = 180.0,
        notify_cooldown_s: float = 600.0,
        clock: Clock | None = None,
    ) -> None:
        self.child_id = child_id
        self.notify_members = notify_members or []
        self.cry_sustain_count = cry_sustain_count
        self.cry_sustain_window_s = cry_sustain_window_s
        self.notify_cooldown_s = notify_cooldown_s
        self._clock = clock or time.monotonic
        self._cry_times: deque[float] = deque()
        self._last_notify: dict[str, float] = {}

    def handle(self, _body_id: str, event: dict[str, Any]) -> list[Action]:
        """body_id 保留给未来多身体→多孩子的映射；MVP 单一 child_id。"""
        typ = event.get("type")
        payload = event.get("payload") or {}
        now = self._clock()
        if typ == "cry_detected":
            return self._on_cry(now, payload)
        if typ == "babble_detected":
            return [RecordAction(self.child_id, "babble", meta={"confidence": payload.get("confidence")})]
        if typ == "finished":
            return [RecordAction(self.child_id, "play", meta={"ref": payload.get("ref"), "reason": payload.get("reason")})]
        if typ == "error":
            return [RecordAction(self.child_id, "error", note=str(payload.get("message") or "")[:500], meta={"code": payload.get("code")})]
        return []

    def _on_cry(self, now: float, payload: dict[str, Any]) -> list[Action]:
        self._cry_times.append(now)
        while self._cry_times and now - self._cry_times[0] > self.cry_sustain_window_s:
            self._cry_times.popleft()
        actions: list[Action] = [RecordAction(self.child_id, "cry", meta={"confidence": payload.get("confidence")})]
        sustained = len(self._cry_times) >= self.cry_sustain_count
        cooled = now - self._last_notify.get("cry", float("-inf")) >= self.notify_cooldown_s
        if sustained and cooled:
            self._last_notify["cry"] = now
            actions += [
                NotifyAction(m, "宝宝持续哭闹，请去看看", kind="alert", title="婴儿房提醒") for m in self.notify_members
            ]
        return actions
