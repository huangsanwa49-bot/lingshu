"""登录与管理接口。

- /v1/auth/*：成员用账号密码 + TOTP 登录，拿到会话 token（门户与以后的家庭 App 共用）
- /v1/admin/*：只接受管理员的门户会话。profile token（含 Hermes 的 admin profile）一律不行，
  这样家人实例里的模型无论如何都发不了 token、改不了账号
"""

from __future__ import annotations

import logging
from dataclasses import asdict
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from .accounts import SESSION_PREFIX, AccountError, Client, LoginFailed, SessionInfo
from .audit import AuditRecord
from .core import Hub
from .policy import Identity

log = logging.getLogger(__name__)


def _hub(request: Request) -> Hub:
    return request.app.state.hub


def bearer(request: Request) -> str | None:
    value = request.headers.get("authorization")
    if not value:
        return None
    scheme, _, token = value.partition(" ")
    return token.strip() if scheme.lower() == "bearer" else None


def client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def session_identity(hub: Hub, s: SessionInfo) -> Identity | None:
    """登录会话 = 本人 L3（已登录本人账号，方案 3.1）。"""
    m = hub.config.policy.members.get(s.member)
    if m is None or m.role == "ward":
        return None
    return Identity(profile=f"session/{s.client}", member=s.member, role=m.role, trust="L3")


async def authenticate_any(request: Request) -> tuple[Identity, SessionInfo | None]:
    """profile token 或登录会话都可以；失败 401 并写审计。"""
    hub = _hub(request)
    token = bearer(request)
    identity: Identity | None = None
    session: SessionInfo | None = None
    if token and token.startswith(SESSION_PREFIX):
        session = await hub.accounts.resolve_session(token)
        identity = session_identity(hub, session) if session else None
    elif token:
        identity = await hub.authenticate(token)
    if identity is None:
        await hub.audit_auth_failure("token 或会话缺失、无效", client_ip=client_ip(request), path=request.url.path)
        raise HTTPException(401, "unauthorized", headers={"WWW-Authenticate": "Bearer"})
    return identity, session


async def require_admin(request: Request) -> tuple[Identity, SessionInfo]:
    identity, session = await authenticate_any(request)
    if session is None or session.client != "portal" or identity.role != "admin":
        await _hub(request).write_audit(
            AuditRecord(
                event="admin",
                status="denied",
                reason="管理接口只接受管理员的门户会话",
                client_ip=client_ip(request),
                detail={"path": request.url.path},
            ).with_identity(identity)
        )
        raise HTTPException(403, "forbidden")
    return identity, session


AdminDep = Annotated[tuple[Identity, SessionInfo], Depends(require_admin)]


async def audit_admin(request: Request, identity: Identity, action: str, *, status: str = "ok", **detail: Any) -> None:
    """管理操作的审计；不记录密码、token、TOTP 密钥。"""
    await _hub(request).write_audit(
        AuditRecord(
            event="admin", status=status, client_ip=client_ip(request), detail={"action": action, **detail}
        ).with_identity(identity)
    )


def _dump(obj: Any) -> dict[str, Any]:
    return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in asdict(obj).items()}


def _account_error(e: AccountError) -> HTTPException:
    return HTTPException(400, str(e))


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LoginBody(_Body):
    username: str = Field(max_length=64)
    password: str = Field(max_length=256)
    totp: str = Field(max_length=16)
    client: Client = "app"


class TokenBody(_Body):
    profile: str = Field(max_length=64)
    note: str | None = Field(default=None, max_length=200)


class AccountBody(_Body):
    member: str = Field(max_length=64)
    username: str = Field(max_length=64)
    password: str = Field(max_length=256)


class PasswordBody(_Body):
    password: str = Field(max_length=256)


router = APIRouter()


# ---- 登录 ----


@router.post("/v1/auth/login")
async def login(body: LoginBody, request: Request) -> dict[str, Any]:
    hub = _hub(request)
    ip = client_ip(request)
    if request.scope.get("xiaojia.gateway") and body.client != "app":
        # 手机入口只签发家庭 App 会话；门户会话只能从门户（内部网络）申请
        raise HTTPException(403, "这个入口只接受家庭 App 登录")
    try:
        token, s = await hub.accounts.login(
            body.username, body.password, body.totp, body.client, client_ip=ip, user_agent=request.headers.get("user-agent")
        )
    except AccountError as e:
        raise HTTPException(503, str(e)) from e
    except LoginFailed as e:
        await hub.write_audit(
            AuditRecord(
                event="login",
                member=e.member,
                status="denied",
                reason=e.audit_reason,
                client_ip=ip,
                detail={"client": body.client, **({"username": body.username} if e.member else {})},
            )
        )
        raise HTTPException(401, str(e)) from e
    m = hub.config.policy.members[s.member]
    await hub.write_audit(
        AuditRecord(
            event="login",
            member=s.member,
            trust="L3",
            status="ok",
            reason="登录成功",
            client_ip=ip,
            detail={"client": s.client, "session_id": s.id},
        )
    )
    return {
        "token": token,
        "expires_at": s.expires_at.isoformat(),
        "member": s.member,
        "name": m.name,
        "role": m.role,
        "client": s.client,
    }


@router.post("/v1/auth/logout")
async def logout(request: Request) -> dict[str, Any]:
    identity, session = await authenticate_any(request)
    if session is None:
        raise HTTPException(400, "只有登录会话可以登出")
    await _hub(request).accounts.revoke_session(session.id)
    await _hub(request).write_audit(
        AuditRecord(event="logout", status="ok", client_ip=client_ip(request), detail={"session_id": session.id}).with_identity(identity)
    )
    return {"ok": True}


# ---- 管理：给成员发通知（测试 App 播报，也供以后的任务完成通知用） ----


class NotifyBody(_Body):
    member: str = Field(max_length=64)
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(default="", max_length=2000)
    kind: str = Field(default="info", pattern="^(info|task|approval|alert)$")


@router.post("/v1/admin/notifications")
async def send_notification(body: NotifyBody, request: Request, admin: AdminDep) -> dict[str, Any]:
    hub = _hub(request)
    m = hub.config.policy.members.get(body.member)
    if m is None or m.role == "ward":
        raise HTTPException(400, "成员不存在或不能接收通知")
    nid = await hub.notifications.add(body.member, body.title, body.body, body.kind)  # type: ignore[arg-type]
    await audit_admin(request, admin[0], "notification.send", notification_id=nid, target_member=body.member, kind=body.kind)
    return {"id": nid}


# ---- 管理：token ----


@router.get("/v1/admin/tokens")
async def list_tokens(request: Request, _: AdminDep) -> list[dict[str, Any]]:
    return [_dump(t) for t in await _hub(request).tokens.list()]


@router.post("/v1/admin/tokens")
async def create_token(body: TokenBody, request: Request, admin: AdminDep) -> dict[str, Any]:
    hub = _hub(request)
    if body.profile not in hub.config.policy.profiles:
        raise HTTPException(400, f"profile {body.profile} 不在 policy.yaml 中")
    token_id, token = await hub.tokens.create(body.profile, body.note)
    await audit_admin(request, admin[0], "token.create", token_id=token_id, target_profile=body.profile)
    return {"id": token_id, "profile": body.profile, "token": token}


@router.post("/v1/admin/tokens/{token_id}/revoke")
async def revoke_token(token_id: int, request: Request, admin: AdminDep) -> dict[str, Any]:
    ok = await _hub(request).tokens.revoke(token_id)
    await audit_admin(request, admin[0], "token.revoke", status="ok" if ok else "error", token_id=token_id)
    if not ok:
        raise HTTPException(404, "没有这个有效 token")
    return {"ok": True}


# ---- 管理：账号 ----


@router.get("/v1/admin/accounts")
async def list_accounts(request: Request, _: AdminDep) -> list[dict[str, Any]]:
    return [_dump(a) for a in await _hub(request).accounts.list()]


@router.post("/v1/admin/accounts")
async def create_account(body: AccountBody, request: Request, admin: AdminDep) -> dict[str, Any]:
    try:
        new = await _hub(request).accounts.create(body.member, body.username, body.password)
    except AccountError as e:
        raise _account_error(e) from e
    await audit_admin(request, admin[0], "account.create", account_id=new.account.id, target_member=body.member)
    return {"account": _dump(new.account), "totp_secret": new.totp_secret, "totp_uri": new.totp_uri}


@router.post("/v1/admin/accounts/{account_id}/password")
async def reset_password(account_id: int, body: PasswordBody, request: Request, admin: AdminDep) -> dict[str, Any]:
    try:
        acc = await _hub(request).accounts.reset_password(account_id, body.password)
    except AccountError as e:
        raise _account_error(e) from e
    await audit_admin(request, admin[0], "account.reset_password", account_id=account_id, target_member=acc.member)
    return _dump(acc)


@router.post("/v1/admin/accounts/{account_id}/totp")
async def reset_totp(account_id: int, request: Request, admin: AdminDep) -> dict[str, Any]:
    try:
        new = await _hub(request).accounts.reset_totp(account_id)
    except AccountError as e:
        raise _account_error(e) from e
    await audit_admin(request, admin[0], "account.reset_totp", account_id=account_id, target_member=new.account.member)
    return {"account": _dump(new.account), "totp_secret": new.totp_secret, "totp_uri": new.totp_uri}


@router.post("/v1/admin/accounts/{account_id}/unlock")
async def unlock_account(account_id: int, request: Request, admin: AdminDep) -> dict[str, Any]:
    try:
        acc = await _hub(request).accounts.unlock(account_id)
    except AccountError as e:
        raise _account_error(e) from e
    await audit_admin(request, admin[0], "account.unlock", account_id=account_id, target_member=acc.member)
    return _dump(acc)


@router.post("/v1/admin/accounts/{account_id}/{action}")
async def set_account_disabled(account_id: int, action: str, request: Request, admin: AdminDep) -> dict[str, Any]:
    if action not in ("disable", "enable"):
        raise HTTPException(404, "not found")
    if action == "disable" and account_id == admin[1].account_id:
        raise HTTPException(400, "不能停用自己的账号")
    try:
        acc = await _hub(request).accounts.set_disabled(account_id, action == "disable")
    except AccountError as e:
        raise _account_error(e) from e
    await audit_admin(request, admin[0], f"account.{action}", account_id=account_id, target_member=acc.member)
    return _dump(acc)


# ---- 管理：会话 ----


@router.get("/v1/admin/sessions")
async def list_sessions(request: Request, admin: AdminDep) -> list[dict[str, Any]]:
    return [{**_dump(s), "current": s.id == admin[1].id} for s in await _hub(request).accounts.list_sessions()]


@router.post("/v1/admin/sessions/{session_id}/revoke")
async def revoke_session(session_id: int, request: Request, admin: AdminDep) -> dict[str, Any]:
    ok = await _hub(request).accounts.revoke_session(session_id)
    await audit_admin(request, admin[0], "session.revoke", status="ok" if ok else "error", session_id=session_id)
    if not ok:
        raise HTTPException(404, "没有这个有效会话")
    return {"ok": True}
