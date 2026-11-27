"""成员账号：密码 + TOTP 登录、会话、管理接口的授权与审计。"""

from __future__ import annotations

import base64
import json

import psycopg
import pytest
from cryptography.exceptions import InvalidTag

from xiaojia_hub.accounts import (
    SecretBox,
    hash_password,
    provisioning_uri,
    totp_at,
    totp_match,
    verify_password,
)

from .conftest import Accounts

# ---- 纯函数 ----


def test_password_hash_roundtrip() -> None:
    h = hash_password("correct-horse-1")
    assert h.startswith("scrypt$") and "correct-horse-1" not in h
    assert verify_password("correct-horse-1", h)
    assert not verify_password("correct-horse-2", h)
    assert not verify_password("x", "garbage")


def test_totp_rfc6238_vector() -> None:
    secret = base64.b32encode(b"12345678901234567890").decode()
    # RFC 6238 附录 B：T=59 → 94287082（8 位），取后 6 位
    assert totp_at(secret, 59 // 30) == "287082"


def test_totp_issuer_uses_product_name() -> None:
    assert "issuer=%E7%81%B5%E6%9E%A2%E7%B3%BB%E7%BB%9F" in provisioning_uri("admin", "JBSWY3DPEHPK3PXP")


def test_totp_window_and_replay() -> None:
    secret = base64.b32encode(b"12345678901234567890").decode()
    now = 59.0
    assert totp_match(secret, "287082", last_step=0, now=now) == 1
    assert totp_match(secret, "287082", last_step=1, now=now) is None  # 用过了
    assert totp_match(secret, "287082", last_step=0, now=now + 30) == 1  # 前一个时间片仍可用
    assert totp_match(secret, "287082", last_step=0, now=now + 90) is None
    assert totp_match(secret, "28708", last_step=0, now=now) is None


def test_secret_box_binds_member() -> None:
    box = SecretBox(SecretBox.generate_key())
    blob = box.seal("JBSWY3DPEHPK3PXP", "admin")
    assert box.open(blob, "admin") == "JBSWY3DPEHPK3PXP"
    with pytest.raises(InvalidTag):
        box.open(blob, "spouse")
    with pytest.raises(ValueError):
        SecretBox("too-short")


# ---- 登录 ----


@pytest.mark.db
async def test_portal_login_and_whoami(accounts: Accounts) -> None:
    await accounts.create("admin", "dad")
    r = await accounts.login("dad")
    assert r.status_code == 200
    body = r.json()
    assert body["member"] == "admin" and body["role"] == "admin" and body["token"].startswith("xjs_")
    who = await accounts.client.get("/v1/whoami", headers={"Authorization": f"Bearer {body['token']}"})
    assert who.status_code == 200
    w = who.json()
    assert (w["member"], w["trust"], w["session"]["client"]) == ("admin", "L3", "portal")
    assert "tools" not in w


@pytest.mark.db
async def test_app_login_identifies_family_member(accounts: Accounts) -> None:
    """以后的家庭 App：登录即知道是哪位家人。"""
    await accounts.create("spouse", "mom")
    headers = await accounts.session("mom", client="app")
    w = (await accounts.client.get("/v1/whoami", headers=headers)).json()
    assert (w["member"], w["name"], w["role"], w["trust"]) == ("spouse", "配偶名字", "member", "L3")


@pytest.mark.db
async def test_wrong_password_or_code_rejected_and_audited(accounts: Accounts, pg: dict[str, str]) -> None:
    await accounts.create("admin", "dad")
    r = await accounts.login("dad", password="wrong-password")
    assert r.status_code == 401 and r.json()["detail"] == "用户名、密码或动态口令错误"
    r = await accounts.login("dad", code="000000")
    assert r.status_code == 401
    r = await accounts.client.post(
        "/v1/auth/login", json={"username": "nobody", "password": "x", "totp": "123456", "client": "portal"}
    )
    assert r.status_code == 401 and r.json()["detail"] == "用户名、密码或动态口令错误"
    with psycopg.connect(pg["owner_url"]) as conn:
        rows = conn.execute(
            "SELECT member, status, reason FROM audit_log WHERE event = 'login' ORDER BY id DESC LIMIT 3"
        ).fetchall()
    assert rows == [(None, "denied", "用户名不存在"), ("admin", "denied", "动态口令错误或已用过"), ("admin", "denied", "密码错误")]


@pytest.mark.db
async def test_totp_code_cannot_be_replayed(accounts: Accounts) -> None:
    await accounts.create("admin", "dad")
    code = accounts.code("dad")
    assert (await accounts.login("dad", code=code)).status_code == 200
    assert (await accounts.login("dad", code=code)).status_code == 401


@pytest.mark.db
async def test_lockout_and_admin_unlock(accounts: Accounts) -> None:
    await accounts.create("admin", "dad")
    await accounts.create("spouse", "mom")
    for _ in range(5):
        assert (await accounts.login("mom", password="wrong-password", client="app")).status_code == 401
    r = await accounts.login("mom", client="app")
    assert r.status_code == 401 and "锁定" in r.json()["detail"]

    admin = await accounts.session("dad")
    mom = await accounts.hub.accounts.get_by_username("mom")
    assert (await accounts.client.post(f"/v1/admin/accounts/{mom.id}/unlock", headers=admin)).status_code == 200
    assert (await accounts.login("mom", client="app")).status_code == 200


@pytest.mark.db
async def test_portal_only_for_admin(accounts: Accounts) -> None:
    await accounts.create("spouse", "mom")
    r = await accounts.login("mom", client="portal")
    assert r.status_code == 401 and "管理员" in r.json()["detail"]


@pytest.mark.db
async def test_logout_revokes_session(accounts: Accounts) -> None:
    await accounts.create("admin", "dad")
    headers = await accounts.session("dad")
    assert (await accounts.client.post("/v1/auth/logout", headers=headers)).status_code == 200
    assert (await accounts.client.get("/v1/whoami", headers=headers)).status_code == 401


@pytest.mark.db
async def test_accounts_disabled_without_secret_key(accounts: Accounts) -> None:
    accounts.hub.accounts._box = None
    r = await accounts.client.post("/v1/auth/login", json={"username": "a", "password": "b", "totp": "1", "client": "app"})
    assert r.status_code == 503


# ---- 管理接口授权 ----


@pytest.mark.db
@pytest.mark.parametrize("who", ["admin_profile_token", "app_session", "spouse_app_session", "none"])
async def test_admin_api_requires_admin_portal_session(accounts: Accounts, who: str) -> None:
    await accounts.create("admin", "dad")
    await accounts.create("spouse", "mom")
    headers = {
        "admin_profile_token": {"Authorization": f"Bearer {accounts.env['tokens']['admin']}"},
        "app_session": await accounts.session("dad", client="app"),
        "spouse_app_session": await accounts.session("mom", client="app"),
        "none": {},
    }[who]
    r = await accounts.client.post("/v1/admin/tokens", json={"profile": "admin"}, headers=headers)
    assert r.status_code == (401 if who == "none" else 403)
    r = await accounts.client.get("/v1/admin/accounts", headers=headers)
    assert r.status_code == (401 if who == "none" else 403)


@pytest.mark.db
async def test_admin_issues_and_revokes_profile_token(accounts: Accounts, pg: dict[str, str]) -> None:
    await accounts.create("admin", "dad")
    admin = await accounts.session("dad")
    c = accounts.client
    r = await c.post("/v1/admin/tokens", json={"profile": "guest", "note": "门户测试"}, headers=admin)
    assert r.status_code == 200
    token, token_id = r.json()["token"], r.json()["id"]
    who = await c.get("/v1/whoami", headers={"Authorization": f"Bearer {token}"})
    assert who.json()["profile"] == "guest"
    assert (await c.post("/v1/admin/tokens", json={"profile": "nope"}, headers=admin)).status_code == 400

    listed = (await c.get("/v1/admin/tokens", headers=admin)).json()
    assert any(t["id"] == token_id and t["revoked_at"] is None for t in listed)
    assert all("token_hash" not in t for t in listed)

    assert (await c.post(f"/v1/admin/tokens/{token_id}/revoke", headers=admin)).status_code == 200
    assert (await c.get("/v1/whoami", headers={"Authorization": f"Bearer {token}"})).status_code == 401

    with psycopg.connect(pg["owner_url"]) as conn:
        actions = [
            r[0]
            for r in conn.execute(
                "SELECT detail->>'action' FROM audit_log WHERE event = 'admin' AND status = 'ok' ORDER BY id DESC LIMIT 2"
            )
        ]
        dump = json.dumps(conn.execute("SELECT row_to_json(a) FROM audit_log a").fetchall(), default=str)
    assert actions == ["token.revoke", "token.create"]
    assert token not in dump


@pytest.mark.db
async def test_admin_manages_accounts(accounts: Accounts, pg: dict[str, str]) -> None:
    await accounts.create("admin", "dad")
    admin = await accounts.session("dad")
    c = accounts.client

    r = await c.post("/v1/admin/accounts", json={"member": "spouse", "username": "mom", "password": "mom-password-1"}, headers=admin)
    assert r.status_code == 200
    created = r.json()
    assert created["totp_uri"].startswith("otpauth://totp/") and created["account"]["member"] == "spouse"
    accounts.secrets["mom"] = created["totp_secret"]
    mom_id = created["account"]["id"]

    for bad in (
        {"member": "baby", "username": "baby", "password": "baby-password-1"},  # 监护对象
        {"member": "spouse", "username": "mom2", "password": "mom-password-1"},  # 已有账号
        {"member": "ghost", "username": "ghost", "password": "ghost-password-1"},
    ):
        assert (await c.post("/v1/admin/accounts", json=bad, headers=admin)).status_code == 400
    weak = {"member": "admin", "username": "x1", "password": "short"}
    assert (await c.post("/v1/admin/accounts", json=weak, headers=admin)).status_code == 400

    mom = await accounts.session("mom", client="app", password="mom-password-1")
    # 重设动态口令：旧会话失效，新密钥可登录
    r = await c.post(f"/v1/admin/accounts/{mom_id}/totp", headers=admin)
    accounts.secrets["mom"] = r.json()["totp_secret"]
    assert (await c.get("/v1/whoami", headers=mom)).status_code == 401
    # 重设密码
    r = await c.post(f"/v1/admin/accounts/{mom_id}/password", json={"password": "new-password-22"}, headers=admin)
    assert r.status_code == 200
    assert (await accounts.login("mom", password="new-password-22", client="app")).status_code == 200
    # 停用：会话失效、不能登录；不能停用自己
    mom = await accounts.session("mom", client="app", password="new-password-22")
    assert (await c.post(f"/v1/admin/accounts/{mom_id}/disable", headers=admin)).status_code == 200
    assert (await c.get("/v1/whoami", headers=mom)).status_code == 401
    assert (await accounts.login("mom", password="new-password-22", client="app")).status_code == 401
    me = await accounts.hub.accounts.get_by_username("dad")
    assert (await c.post(f"/v1/admin/accounts/{me.id}/disable", headers=admin)).status_code == 400
    assert (await c.post(f"/v1/admin/accounts/{mom_id}/enable", headers=admin)).status_code == 200

    # 审计里没有密码与 TOTP 密钥
    with psycopg.connect(pg["owner_url"]) as conn:
        dump = json.dumps(conn.execute("SELECT row_to_json(a) FROM audit_log a").fetchall(), default=str)
    for secret in ("mom-password-1", "new-password-22", created["totp_secret"], accounts.secrets["mom"]):
        assert secret not in dump


@pytest.mark.db
async def test_admin_sees_and_revokes_sessions(accounts: Accounts) -> None:
    await accounts.create("admin", "dad")
    await accounts.create("spouse", "mom")
    admin = await accounts.session("dad")
    mom = await accounts.session("mom", client="app")
    sessions = (await accounts.client.get("/v1/admin/sessions", headers=admin)).json()
    assert {s["member"] for s in sessions} == {"admin", "spouse"}
    assert sum(s["current"] for s in sessions) == 1
    mom_session = next(s for s in sessions if s["member"] == "spouse")
    assert (await accounts.client.post(f"/v1/admin/sessions/{mom_session['id']}/revoke", headers=admin)).status_code == 200
    assert (await accounts.client.get("/v1/whoami", headers=mom)).status_code == 401


@pytest.mark.db
async def test_config_endpoint_accepts_admin_portal_session_only(accounts: Accounts) -> None:
    await accounts.create("admin", "dad")
    assert (await accounts.client.get("/v1/config", headers=await accounts.session("dad"))).status_code == 200
    assert (await accounts.client.get("/v1/config", headers=await accounts.session("dad", client="app"))).status_code == 403
