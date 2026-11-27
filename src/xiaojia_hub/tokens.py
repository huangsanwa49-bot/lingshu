"""profile 的 API token：只存哈希，映射到 profile；profile 再由配置映射为（成员，可信度）。"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime

from psycopg_pool import AsyncConnectionPool

TOKEN_PREFIX = "xjh_"
_SHOWN_PREFIX_LEN = len(TOKEN_PREFIX) + 6


def generate_token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def hash_token(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8")).digest()


@dataclass(frozen=True)
class TokenInfo:
    id: int
    profile: str
    prefix: str
    note: str | None
    created_at: datetime
    revoked_at: datetime | None


class TokenStore:
    def __init__(self, pool: AsyncConnectionPool):
        self._pool = pool

    async def create(self, profile: str, note: str | None = None) -> tuple[int, str]:
        """返回（id，明文 token）。明文只在此刻出现一次。"""
        token = generate_token()
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO api_tokens (profile, token_hash, prefix, note) VALUES (%s, %s, %s, %s) RETURNING id",
                (profile, hash_token(token), token[:_SHOWN_PREFIX_LEN], note),
            )
            row = await cur.fetchone()
        assert row is not None
        return row[0], token

    async def resolve(self, token: str) -> str | None:
        """有效 token → profile 名；未知或已吊销 → None。"""
        if not token.startswith(TOKEN_PREFIX):
            return None
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "SELECT profile FROM api_tokens WHERE token_hash = %s AND revoked_at IS NULL",
                (hash_token(token),),
            )
            row = await cur.fetchone()
        return row[0] if row else None

    async def revoke(self, token_id: int) -> bool:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE api_tokens SET revoked_at = now() WHERE id = %s AND revoked_at IS NULL", (token_id,)
            )
            return cur.rowcount == 1

    async def list(self) -> list[TokenInfo]:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "SELECT id, profile, prefix, note, created_at, revoked_at FROM api_tokens ORDER BY id"
            )
            return [TokenInfo(*r) for r in await cur.fetchall()]
