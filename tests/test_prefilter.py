"""事件预筛规则引擎的单元测试。"""

from __future__ import annotations

from lingshu_prefilter.rules import NotifyAction, RecordAction, RuleEngine


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


def test_cry_records_every_time() -> None:
    c = Clock()
    e = RuleEngine(child_id="baby", notify_members=["admin"], cry_sustain_count=3, clock=c)
    assert e.handle("nursery-01", {"type": "cry_detected", "payload": {"confidence": 0.9}}) == [
        RecordAction("baby", "cry", meta={"confidence": 0.9})
    ]


def test_sustained_cry_notifies_then_cools_down() -> None:
    c = Clock()
    e = RuleEngine(
        child_id="baby", notify_members=["admin", "spouse"], cry_sustain_count=3, notify_cooldown_s=600, clock=c
    )
    for _ in range(2):
        assert all(isinstance(a, RecordAction) for a in e.handle("n", {"type": "cry_detected", "payload": {}}))
    acts = e.handle("n", {"type": "cry_detected", "payload": {}})
    assert {n.member for n in acts if isinstance(n, NotifyAction)} == {"admin", "spouse"}
    # 冷却期内再持续哭，不再通知
    c.advance(10)
    for _ in range(3):
        assert all(not isinstance(a, NotifyAction) for a in e.handle("n", {"type": "cry_detected", "payload": {}}))
    # 冷却结束后再次持续，又通知
    c.advance(600)
    for _ in range(2):
        e.handle("n", {"type": "cry_detected", "payload": {}})
    assert any(isinstance(a, NotifyAction) for a in e.handle("n", {"type": "cry_detected", "payload": {}}))


def test_cry_window_expires() -> None:
    c = Clock()
    e = RuleEngine(
        child_id="baby", notify_members=["admin"], cry_sustain_count=3, cry_sustain_window_s=180, notify_cooldown_s=0, clock=c
    )
    e.handle("n", {"type": "cry_detected", "payload": {}})
    e.handle("n", {"type": "cry_detected", "payload": {}})
    c.advance(181)
    # 旧的两次已出窗口，这次不应判定为持续哭闹
    assert all(not isinstance(a, NotifyAction) for a in e.handle("n", {"type": "cry_detected", "payload": {}}))


def test_babble_play_error_record() -> None:
    e = RuleEngine(child_id="baby", clock=Clock())
    assert e.handle("n", {"type": "babble_detected", "payload": {"confidence": 0.8}}) == [
        RecordAction("baby", "babble", meta={"confidence": 0.8})
    ]
    assert e.handle("n", {"type": "finished", "payload": {"ref": "poetry-yong-e", "reason": "natural"}}) == [
        RecordAction("baby", "play", meta={"ref": "poetry-yong-e", "reason": "natural"})
    ]
    assert e.handle("n", {"type": "error", "payload": {"code": "X", "message": "boom"}}) == [
        RecordAction("baby", "error", note="boom", meta={"code": "X"})
    ]
    assert e.handle("n", {"type": "started", "payload": {}}) == []
