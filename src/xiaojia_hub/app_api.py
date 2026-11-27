"""家庭 App 接口（/v1/app/*）。只接受家庭 App 的登录会话（client=app）。

- me：我是谁（登录即识别家人）
- brief：小助理播报（问候、关心、天气、未读数）
- chat：对话，转给该成员的 Hermes profile；内容不入库，审计只记长度与耗时
- notifications：长轮询取通知、标记已读

后续的设备控制、R3 审批等以新的路由模块加在这里，App 端对应新增功能模块。
"""

from __future__ import annotations

import time
import uuid
from datetime import datetime
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from .accounts import SessionInfo
from .admin_api import authenticate_any, client_ip
from .audit import AuditRecord
from .chat import (
    ChatError,
    ChatTurn,
    care_line,
    chat_profile_for,
    period_greeting,
    weather_data,
    weather_summary_from_data,
)
from .core import Hub
from .policy import Identity

API_VERSION = 1
FEATURES = ["chat", "brief", "notifications"]  # App 按此显示功能模块；以后加 "devices"、"approvals"、"voice"


def _hub(request: Request) -> Hub:
    return request.app.state.hub


async def require_app_session(request: Request) -> tuple[Identity, SessionInfo]:
    identity, session = await authenticate_any(request)
    if session is None or session.client != "app":
        raise HTTPException(403, "只接受家庭 App 的登录会话")
    return identity, session


AppDep = Annotated[tuple[Identity, SessionInfo], Depends(require_app_session)]


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ChatMessage(_Body):
    role: str = Field(pattern="^(user|assistant)$")
    content: str = Field(min_length=1, max_length=4000)


class ChatBody(_Body):
    conversation_id: uuid.UUID
    messages: list[ChatMessage] = Field(min_length=1, max_length=40)


router = APIRouter(prefix="/v1/app")


@router.get("/me")
async def me(request: Request, ctx: AppDep) -> dict[str, Any]:
    identity, session = ctx
    hub = _hub(request)
    m = hub.config.policy.members[identity.member or ""]
    return {
        "member": identity.member,
        "name": m.name,
        "role": m.role,
        "trust": identity.trust,
        "session": {"id": session.id, "expires_at": session.expires_at.isoformat()},
        "api_version": API_VERSION,
        "features": FEATURES,
    }


@router.get("/brief")
async def brief(request: Request, ctx: AppDep) -> dict[str, Any]:
    identity, _ = ctx
    hub = _hub(request)
    member = identity.member or ""
    now = datetime.now(ZoneInfo(hub.timezone))
    name = hub.config.policy.members[member].name
    weather = await weather_data(hub.ha)
    summary = weather_summary_from_data(weather)
    care = care_line(now, member)
    unread = await hub.notifications.unread_count(member)
    parts = [f"{name}，{period_greeting(now.hour)}。"]
    if summary:
        parts.append(summary + "。")
    parts.append(care)
    if unread:
        parts.append(f"你有 {unread} 条未读通知。")
    return {
        "greeting": f"{name}，{period_greeting(now.hour)}",
        "care": care,
        "weather": weather,
        "unread": unread,
        "speech": "".join(parts),
        "time": now.isoformat(),
    }


@router.post("/chat")
async def chat(body: ChatBody, request: Request, ctx: AppDep) -> dict[str, Any]:
    identity, session = ctx
    hub = _hub(request)
    member = identity.member or ""
    profile = chat_profile_for(hub.config, member)
    if profile is None:
        raise HTTPException(403, "你的对话 profile 还没有配置")
    if body.messages[-1].role != "user":
        raise HTTPException(400, "最后一条必须是你说的话")
    t0 = time.perf_counter()
    status, error, reply = "ok", None, ""
    try:
        reply = await hub.chat.reply(
            profile=profile,
            member=member,
            conversation_id=str(body.conversation_id),
            turns=[ChatTurn(m.role, m.content) for m in body.messages],
        )
    except ChatError as e:
        status, error = "error", str(e)
    await hub.write_audit(
        AuditRecord(
            event="chat",
            status=status,
            error=error,
            duration_ms=(time.perf_counter() - t0) * 1000,
            client_ip=client_ip(request),
            # 对话内容是个人内容（R2），只记长度
            detail={
                "backend": hub.chat.kind,
                "chat_profile": profile,
                "session_id": session.id,
                "turns": len(body.messages),
                "chars_in": len(body.messages[-1].content),
                "chars_out": len(reply),
            },
        ).with_identity(identity)
    )
    if error:
        raise HTTPException(502, error)
    return {"reply": reply, "backend": hub.chat.kind}


@router.get("/notifications")
async def notifications(
    request: Request,
    ctx: AppDep,
    after: Annotated[int, Query(ge=0)] = 0,
    wait: Annotated[int, Query(ge=0, le=30)] = 0,
) -> dict[str, Any]:
    identity, _ = ctx
    store = _hub(request).notifications
    member = identity.member or ""
    items = await (store.wait_after(member, after, wait) if wait else store.after(member, after))
    return {
        "items": [
            {"id": n.id, "kind": n.kind, "title": n.title, "body": n.body, "created_at": n.created_at.isoformat(), "read": n.read_at is not None}
            for n in items
        ],
        "latest_id": items[-1].id if items else max(after, 0),
    }


@router.post("/notifications/{notification_id}/read")
async def mark_read(notification_id: int, request: Request, ctx: AppDep) -> dict[str, Any]:
    identity, _ = ctx
    ok = await _hub(request).notifications.mark_read(identity.member or "", notification_id)
    return {"ok": ok}
