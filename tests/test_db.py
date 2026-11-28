"""token 只存哈希；审计表在数据库层只追加。"""

from __future__ import annotations

import uuid

import psycopg
import pytest

from lingshu_hub.audit import AuditLog, AuditRecord
from lingshu_hub.db import open_pool
from lingshu_hub.tokens import TokenStore, hash_token

pytestmark = pytest.mark.db


async def test_token_roundtrip_and_revoke(pg: dict[str, str]) -> None:
    pool = await open_pool(pg["app_url"])
    try:
        store = TokenStore(pool)
        tid, token = await store.create("admin", note="t")
        assert await store.resolve(token) == "admin"
        assert await store.resolve(token + "x") is None
        assert await store.resolve("not-a-token") is None
        assert await store.revoke(tid)
        assert await store.resolve(token) is None
        assert not await store.revoke(tid)
    finally:
        await pool.close()


async def test_plaintext_token_not_stored(pg: dict[str, str]) -> None:
    pool = await open_pool(pg["app_url"])
    try:
        token = (await TokenStore(pool).create("guest"))[1]
    finally:
        await pool.close()
    with psycopg.connect(pg["owner_url"]) as conn:
        rows = conn.execute("SELECT token_hash, prefix FROM api_tokens").fetchall()
    assert all(token.encode() not in bytes(h) for h, _ in rows)
    assert any(bytes(h) == hash_token(token) for h, _ in rows)
    assert all(len(p) < len(token) // 3 for _, p in rows)


async def test_app_account_cannot_change_audit(pg: dict[str, str]) -> None:
    pool = await open_pool(pg["app_url"])
    try:
        rid = uuid.uuid4()
        await AuditLog(pool).write(AuditRecord(event="test", request_id=rid, status="ok"))
    finally:
        await pool.close()
    with psycopg.connect(pg["app_url"], autocommit=True) as conn:
        assert conn.execute("SELECT count(*) FROM audit_log WHERE request_id = %s", (rid,)).fetchone()[0] == 1
        for stmt in (
            "UPDATE audit_log SET status = 'x' WHERE request_id = %s",
            "DELETE FROM audit_log WHERE request_id = %s",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(stmt, (rid,))
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("TRUNCATE audit_log")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("DROP TRIGGER audit_log_no_update_delete ON audit_log")


def test_trigger_blocks_even_owner(pg: dict[str, str]) -> None:
    with psycopg.connect(pg["owner_url"], autocommit=True) as conn:
        conn.execute(
            "INSERT INTO audit_log (request_id, event) VALUES (%s, 'owner-test')", (uuid.uuid4(),)
        )
        with pytest.raises(psycopg.errors.RaiseException, match="只允许追加"):
            conn.execute("UPDATE audit_log SET status = 'x' WHERE event = 'owner-test'")
        with pytest.raises(psycopg.errors.RaiseException, match="只允许追加"):
            conn.execute("DELETE FROM audit_log WHERE event = 'owner-test'")
        with pytest.raises(psycopg.errors.RaiseException, match="只允许追加"):
            conn.execute("TRUNCATE audit_log")


def test_migrate_is_idempotent(pg: dict[str, str]) -> None:
    from lingshu_hub.db import migrate

    from .conftest import APP_DB_PASSWORD

    assert migrate(pg["owner_url"], APP_DB_PASSWORD) == []
