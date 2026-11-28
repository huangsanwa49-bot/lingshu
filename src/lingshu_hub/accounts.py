"""成员登录：账号密码 + TOTP，签发登录会话。运维门户与以后的家庭 App 共用。

- 密码：scrypt（标准库），在线程里算，不阻塞事件循环
- TOTP：RFC 6238（SHA-1、30 秒、6 位，前后各容忍一个时间片），同一时间片的码只能用一次
- TOTP 密钥：AES-GCM 加密后入库，加密密钥只在 Hub 的环境变量里
- 会话 token 只存 SHA-256；门户会话只发给管理员
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import os
import secrets
import struct
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
from urllib.parse import quote, urlencode

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from psycopg_pool import AsyncConnectionPool

from .config import HubConfig

Client = Literal["portal", "app"]
SESSION_PREFIX = "lss_"
TOTP_ISSUER = "lingshu"

# ---- 密码 ----

_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2**15, 8, 1
_SCRYPT_MAXMEM = 64 * 1024 * 1024
MIN_PASSWORD_LEN = 10


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, maxmem=_SCRYPT_MAXMEM
    )
    b64 = base64.urlsafe_b64encode
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${b64(salt).decode()}${b64(dk).decode()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, dk = stored.split("$")
        if scheme != "scrypt":
            return False
        expected = base64.urlsafe_b64decode(dk)
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=base64.urlsafe_b64decode(salt),
            n=int(n),
            r=int(r),
            p=int(p),
            maxmem=_SCRYPT_MAXMEM,
            dklen=len(expected),
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


# 用户名不存在时也算一次哈希，避免靠响应时间判断账号是否存在
_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


def check_password_strength(password: str) -> None:
    if len(password) < MIN_PASSWORD_LEN:
        raise AccountError(f"密码至少 {MIN_PASSWORD_LEN} 位")


# ---- TOTP ----

TOTP_PERIOD = 30
TOTP_DIGITS = 6


def new_totp_secret() -> str:
    return base64.b32encode(os.urandom(20)).decode("ascii")


def totp_at(secret_b32: str, step: int) -> str:
    key = base64.b32decode(secret_b32 + "=" * (-len(secret_b32) % 8))
    digest = hmac.new(key, struct.pack(">Q", step), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % 10**TOTP_DIGITS
    return str(code).zfill(TOTP_DIGITS)


def totp_match(secret_b32: str, code: str, *, last_step: int, now: float | None = None) -> int | None:
    """匹配成功返回命中的时间片序号；已用过的时间片（≤ last_step）不再接受。"""
    code = code.strip().replace(" ", "")
    if len(code) != TOTP_DIGITS or not code.isdigit():
        return None
    current = int((time.time() if now is None else now) // TOTP_PERIOD)
    for step in (current - 1, current, current + 1):
        if step > last_step and hmac.compare_digest(totp_at(secret_b32, step), code):
            return step
    return None


def provisioning_uri(username: str, secret_b32: str) -> str:
    label = quote(f"{TOTP_ISSUER}:{username}")
    query = urlencode({"secret": secret_b32, "issuer": TOTP_ISSUER, "digits": TOTP_DIGITS, "period": TOTP_PERIOD})
    return f"otpauth://totp/{label}?{query}"


class SecretBox:
    """用 Hub 的 secret_key 加密 TOTP 密钥；成员 ID 作为附加数据，密文不能挪给别人用。"""

    def __init__(self, key_b64: str):
        try:
            key = base64.urlsafe_b64decode(key_b64 + "=" * (-len(key_b64) % 4))
        except ValueError as e:
            raise ValueError("LINGSHU_SECRET_KEY 不是有效的 base64") from e
        if len(key) != 32:
            raise ValueError("LINGSHU_SECRET_KEY 必须是 32 字节（urlsafe base64）")
        self._aead = AESGCM(key)

    @staticmethod
    def generate_key() -> str:
        return base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")

    def seal(self, plaintext: str, aad: str) -> bytes:
        nonce = os.urandom(12)
        return nonce + self._aead.encrypt(nonce, plaintext.encode("utf-8"), aad.encode("utf-8"))

    def open(self, blob: bytes, aad: str) -> str:
        blob = bytes(blob)
        return self._aead.decrypt(blob[:12], blob[12:], aad.encode("utf-8")).decode("utf-8")


# ---- 账号与会话 ----


class AccountError(Exception):
    """可以原样告诉管理员的错误。"""


class LoginFailed(Exception):
    def __init__(self, message: str, *, audit_reason: str, member: str | None = None):
        super().__init__(message)
        self.audit_reason = audit_reason
        self.member = member


@dataclass(frozen=True)
class AccountInfo:
    id: int
    member: str
    username: str
    failed_attempts: int
    locked_until: datetime | None
    disabled_at: datetime | None
    created_at: datetime
    updated_at: datetime
    locked: bool = False


@dataclass(frozen=True)
class SessionInfo:
    id: int
    account_id: int
    member: str
    client: Client
    created_at: datetime
    expires_at: datetime
    last_seen_at: datetime
    revoked_at: datetime | None = None
    client_ip: str | None = None
    user_agent: str | None = None


@dataclass(frozen=True)
class NewAccount:
    account: AccountInfo
    totp_secret: str
    totp_uri: str


def hash_session_token(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8")).digest()


_ACCOUNT_COLS = (
    "id, member, username, failed_attempts, locked_until, disabled_at, created_at, updated_at,"
    " coalesce(locked_until > now(), false) AS locked"
)
_SESSION_COLS = (
    "id, account_id, member, client, created_at, expires_at, last_seen_at, revoked_at, client_ip, user_agent"
)


class AccountService:
    def __init__(
        self,
        pool: AsyncConnectionPool,
        config: HubConfig,
        secret_key: str | None,
        *,
        portal_session_hours: int = 12,
        app_session_days: int = 30,
        max_failures: int = 5,
        lock_minutes: int = 15,
    ):
        self._pool = pool
        self._config = config
        self._box = SecretBox(secret_key) if secret_key else None
        self._ttl: dict[Client, timedelta] = {
            "portal": timedelta(hours=portal_session_hours),
            "app": timedelta(days=app_session_days),
        }
        self._max_failures = max_failures
        self._lock = timedelta(minutes=lock_minutes)
        self.clock = time.time  # 测试里替换，以便连续登录

    @property
    def enabled(self) -> bool:
        return self._box is not None

    def _require_box(self) -> SecretBox:
        if self._box is None:
            raise AccountError("lingshu 未配置 LINGSHU_SECRET_KEY，账号功能不可用")
        return self._box

    def _check_member(self, member: str) -> None:
        m = self._config.policy.members.get(member)
        if m is None:
            raise AccountError(f"成员 {member} 不在 policy.yaml 中")
        if m.role == "ward":
            raise AccountError("监护对象不能有登录账号")

    # ---- 管理 ----

    async def create(self, member: str, username: str, password: str) -> NewAccount:
        box = self._require_box()
        self._check_member(member)
        username = username.strip()
        if not (2 <= len(username) <= 32) or not username.replace("_", "").replace("-", "").isalnum():
            raise AccountError("用户名为 2～32 位字母、数字、- 或 _")
        check_password_strength(password)
        secret = new_totp_secret()
        pw_hash = await asyncio.to_thread(hash_password, password)
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "SELECT member, username FROM accounts WHERE member = %s OR username = %s", (member, username)
            )
            if await cur.fetchone():
                raise AccountError("该成员已有账号，或用户名已被占用")
            cur = await conn.execute(
                f"INSERT INTO accounts (member, username, password_hash, totp_secret_enc)"
                f" VALUES (%s, %s, %s, %s) RETURNING {_ACCOUNT_COLS}",
                (member, username, pw_hash, box.seal(secret, member)),
            )
            row = await cur.fetchone()
        assert row is not None
        return NewAccount(AccountInfo(*row), secret, provisioning_uri(username, secret))

    async def list(self) -> list[AccountInfo]:
        async with self._pool.connection() as conn:
            cur = await conn.execute(f"SELECT {_ACCOUNT_COLS} FROM accounts ORDER BY id")
            return [AccountInfo(*r) for r in await cur.fetchall()]

    async def get(self, account_id: int) -> AccountInfo:
        async with self._pool.connection() as conn:
            cur = await conn.execute(f"SELECT {_ACCOUNT_COLS} FROM accounts WHERE id = %s", (account_id,))
            row = await cur.fetchone()
        if row is None:
            raise AccountError("账号不存在")
        return AccountInfo(*row)

    async def get_by_username(self, username: str) -> AccountInfo:
        async with self._pool.connection() as conn:
            cur = await conn.execute(f"SELECT {_ACCOUNT_COLS} FROM accounts WHERE username = %s", (username,))
            row = await cur.fetchone()
        if row is None:
            raise AccountError("账号不存在")
        return AccountInfo(*row)

    async def reset_password(self, account_id: int, password: str) -> AccountInfo:
        check_password_strength(password)
        pw_hash = await asyncio.to_thread(hash_password, password)
        await self._update(account_id, "password_hash = %s, failed_attempts = 0, locked_until = NULL", (pw_hash,))
        await self.revoke_sessions_of(account_id)
        return await self.get(account_id)

    async def reset_totp(self, account_id: int) -> NewAccount:
        box = self._require_box()
        acc = await self.get(account_id)
        secret = new_totp_secret()
        await self._update(account_id, "totp_secret_enc = %s, totp_last_step = 0", (box.seal(secret, acc.member),))
        await self.revoke_sessions_of(account_id)
        return NewAccount(await self.get(account_id), secret, provisioning_uri(acc.username, secret))

    async def unlock(self, account_id: int) -> AccountInfo:
        await self._update(account_id, "failed_attempts = 0, locked_until = NULL", ())
        return await self.get(account_id)

    async def set_disabled(self, account_id: int, disabled: bool) -> AccountInfo:
        await self._update(account_id, "disabled_at = " + ("now()" if disabled else "NULL"), ())
        if disabled:
            await self.revoke_sessions_of(account_id)
        return await self.get(account_id)

    async def _update(self, account_id: int, assignments: str, params: tuple) -> None:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                f"UPDATE accounts SET {assignments}, updated_at = now() WHERE id = %s", (*params, account_id)
            )
            if cur.rowcount != 1:
                raise AccountError("账号不存在")

    # ---- 登录 ----

    async def login(
        self,
        username: str,
        password: str,
        totp_code: str,
        client: Client,
        *,
        client_ip: str | None = None,
        user_agent: str | None = None,
    ) -> tuple[str, SessionInfo]:
        """成功返回（明文会话 token，会话）；失败抛 LoginFailed，给用户的提示不区分用户名与密码错误。"""
        box = self._require_box()
        generic = "用户名、密码或动态口令错误"
        async with self._pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                "SELECT id, member, password_hash, totp_secret_enc, totp_last_step, failed_attempts,"
                " locked_until > now(), disabled_at IS NOT NULL"
                " FROM accounts WHERE username = %s FOR UPDATE",
                (username.strip(),),
            )
            row = await cur.fetchone()
            if row is None:
                await asyncio.to_thread(verify_password, password, _DUMMY_HASH)
                raise LoginFailed(generic, audit_reason="用户名不存在")
            acc_id, member, pw_hash, totp_enc, last_step, failures, locked, disabled = row
            if disabled:
                raise LoginFailed("账号已停用", audit_reason="账号已停用", member=member)
            if locked:
                raise LoginFailed("失败次数过多，账号暂时锁定，请稍后再试", audit_reason="账号锁定中", member=member)

            pw_ok = await asyncio.to_thread(verify_password, password, pw_hash)
            step = totp_match(box.open(totp_enc, member), totp_code, last_step=last_step, now=self.clock()) if pw_ok else None
            if step is None:
                failures += 1
                if failures >= self._max_failures:
                    await conn.execute(
                        "UPDATE accounts SET failed_attempts = 0, locked_until = now() + %s WHERE id = %s",
                        (self._lock, acc_id),
                    )
                    reason = "密码或动态口令错误，已锁定"
                else:
                    await conn.execute("UPDATE accounts SET failed_attempts = %s WHERE id = %s", (failures, acc_id))
                    reason = "密码错误" if not pw_ok else "动态口令错误或已用过"
                # 在事务里抛异常会回滚计数，所以先提交再抛
                failed = LoginFailed(generic, audit_reason=reason, member=member)
            else:
                failed = None

            if failed is None:
                m = self._config.policy.members.get(member)
                if m is None or m.role == "ward":
                    failed = LoginFailed("该成员已不在家庭配置中", audit_reason="成员不在配置中", member=member)
                elif client == "portal" and m.role != "admin":
                    failed = LoginFailed("运维门户只允许管理员登录", audit_reason="非管理员登录门户", member=member)
                else:
                    await conn.execute(
                        "UPDATE accounts SET failed_attempts = 0, locked_until = NULL, totp_last_step = %s"
                        " WHERE id = %s",
                        (step, acc_id),
                    )
                    token = SESSION_PREFIX + secrets.token_urlsafe(32)
                    cur = await conn.execute(
                        f"INSERT INTO sessions (account_id, member, client, token_hash, expires_at, client_ip, user_agent)"
                        f" VALUES (%s, %s, %s, %s, now() + %s, %s, %s) RETURNING {_SESSION_COLS}",
                        (acc_id, member, client, hash_session_token(token), self._ttl[client], client_ip, (user_agent or "")[:200]),
                    )
                    srow = await cur.fetchone()
                    assert srow is not None
                    return token, SessionInfo(*srow)
        raise failed

    # ---- 会话 ----

    async def resolve_session(self, token: str) -> SessionInfo | None:
        if not token.startswith(SESSION_PREFIX):
            return None
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                f"SELECT s.{_SESSION_COLS.replace(', ', ', s.')} FROM sessions s JOIN accounts a ON a.id = s.account_id"
                " WHERE s.token_hash = %s AND s.revoked_at IS NULL AND s.expires_at > now() AND a.disabled_at IS NULL",
                (hash_session_token(token),),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            info = SessionInfo(*row)
            # last_seen 每分钟最多更新一次
            await conn.execute(
                "UPDATE sessions SET last_seen_at = now() WHERE id = %s AND last_seen_at < now() - interval '1 minute'",
                (info.id,),
            )
        return info

    async def list_sessions(self, *, active_only: bool = True) -> list[SessionInfo]:
        where = "WHERE revoked_at IS NULL AND expires_at > now()" if active_only else ""
        async with self._pool.connection() as conn:
            cur = await conn.execute(f"SELECT {_SESSION_COLS} FROM sessions {where} ORDER BY id DESC LIMIT 200")
            return [SessionInfo(*r) for r in await cur.fetchall()]

    async def revoke_session(self, session_id: int) -> bool:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE sessions SET revoked_at = now() WHERE id = %s AND revoked_at IS NULL", (session_id,)
            )
            return cur.rowcount == 1

    async def revoke_sessions_of(self, account_id: int) -> int:
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                "UPDATE sessions SET revoked_at = now() WHERE account_id = %s AND revoked_at IS NULL", (account_id,)
            )
            return cur.rowcount
