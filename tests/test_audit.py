from __future__ import annotations

from lingshu_hub.audit import AuditRecord, args_digest, should_redact


def test_r2_args_only_hashed() -> None:
    assert should_redact("R2", False)
    assert should_redact(None, False)  # 未登记的工具
    assert should_redact("R0", True)
    assert not should_redact("R0", False)
    assert not should_redact("R3", False)

    rec = AuditRecord(event="tool_call").with_args({"text": "私事"}, redact=True)
    assert rec.args is None and rec.args_digest == args_digest({"text": "私事"})


def test_digest_is_order_independent() -> None:
    assert args_digest({"a": 1, "b": 2}) == args_digest({"b": 2, "a": 1})
    assert args_digest({"a": 1}) != args_digest({"a": 2})
