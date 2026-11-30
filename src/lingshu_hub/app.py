"""FastAPI 应用：健康检查、管理接口、MCP 服务（Streamable HTTP，路径 /mcp）。

鉴权：`Authorization: Bearer <profile token>`。MCP 请求在进入 SDK 之前先验 token，
无效直接 401 并写审计；有效则把身份放进 ASGI scope，供工具处理函数逐次判定权限。
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncIterator
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from mcp import types
from mcp.server.lowlevel import Server
from starlette.types import ASGIApp, Receive, Scope, Send

from . import __version__
from .accounts import AccountService
from .admin_api import authenticate_any
from .admin_api import router as admin_router
from .app_api import router as app_router
from .body import BodyBridge, MqttBodyBridge, NullBodyBridge
from .chat import ChatBackend, HermesChatBackend
from .config import load_config
from .content import load_catalog
from .core import Hub, Notifier
from .db import open_pool
from .ha import FakeHomeAssistant, HomeAssistant, RestHomeAssistant
from .policy import Identity
from .settings import Settings
from .web import bearer, client_ip_of_scope

log = logging.getLogger(__name__)

_IDENTITY_KEY = "lingshu.identity"


class BearerAuthMiddleware:
    """包在 MCP 应用外层的 ASGI 中间件。"""

    def __init__(self, app: ASGIApp, fastapi_app: FastAPI):
        self.app = app
        self.fastapi_app = fastapi_app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # 应用挂在根路径上，只负责 /mcp；其他未匹配路径直接 404，
        # 不验 token、也不写审计，免得扫描请求把审计表灌满。
        if scope["path"] != "/mcp":
            await JSONResponse({"detail": "Not Found"}, status_code=404)(scope, receive, send)
            return
        hub: Hub = self.fastapi_app.state.hub
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        identity = await hub.authenticate(bearer(headers))
        if identity is None:
            await hub.audit_auth_failure(
                "token 缺失或无效", client_ip=client_ip_of_scope(scope), path=scope["path"]
            )
            resp = JSONResponse({"error": "unauthorized"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})
            await resp(scope, receive, send)
            return
        scope[_IDENTITY_KEY] = identity
        await self.app(scope, receive, send)


def build_mcp_server(app: FastAPI) -> Server:
    def ident(ctx: Any) -> tuple[Identity, str | None]:
        request = ctx.request
        identity = request.scope.get(_IDENTITY_KEY) if request is not None else None
        if identity is None:  # 中间件保证不会发生；防御性拒绝
            raise PermissionError("unauthenticated")
        return identity, client_ip_of_scope(request.scope)

    async def on_list_tools(ctx: Any, params: types.PaginatedRequestParams | None) -> types.ListToolsResult:
        hub: Hub = app.state.hub
        identity, ip = ident(ctx)
        tools = await hub.list_tools(identity, client_ip=ip)
        return types.ListToolsResult(
            tools=[types.Tool(name=t.mcp_name, description=t.description, input_schema=t.input_schema()) for t in tools]
        )

    async def on_call_tool(ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        hub: Hub = app.state.hub
        identity, ip = ident(ctx)
        outcome = await hub.call(identity, params.name, params.arguments, client_ip=ip)
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=outcome.as_text())], is_error=outcome.is_error
        )

    return Server(
        "lingshu-hub",
        version=__version__,
        instructions="lingshu家庭工具网关。每个工具按调用方 token 对应的成员与可信度判定权限。",
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
    )


def _make_ha(settings: Settings) -> HomeAssistant:
    if not settings.ha_url:
        log.warning("未配置 LINGSHU_HA_URL，使用内置的假 Home Assistant")
        return FakeHomeAssistant()
    if settings.ha_token is None:
        raise RuntimeError("配置了 LINGSHU_HA_URL 但缺少 LINGSHU_HA_TOKEN")
    return RestHomeAssistant(settings.ha_url, settings.ha_token.get_secret_value(), settings.ha_timeout_seconds)


def _make_chat(settings: Settings) -> ChatBackend | None:
    """未配置 Hermes 时返回 None，由 Hub 用模拟回复。"""
    if not settings.hermes_url:
        log.warning("未配置 LINGSHU_HERMES_URL，家庭 App 对话使用模拟回复")
        return None
    key = settings.hermes_api_key.get_secret_value() if settings.hermes_api_key else None
    key = key or None
    return HermesChatBackend(settings.hermes_url, key, settings.chat_timeout_seconds)


def _make_body_bridge(settings: Settings) -> BodyBridge:
    if not settings.mqtt_url:
        log.warning("未配置 LINGSHU_MQTT_URL，身体指令只记录不下发（NullBodyBridge）")
        return NullBodyBridge()
    password = settings.mqtt_password.get_secret_value() if settings.mqtt_password else None
    return MqttBodyBridge.from_url(settings.mqtt_url, username=settings.mqtt_username, password=password)


def create_app(
    settings: Settings | None = None,
    *,
    ha: HomeAssistant | None = None,
    notifier: Notifier | None = None,
    chat: ChatBackend | None = None,
) -> FastAPI:
    settings = settings or Settings()

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        config = load_config(settings.policy_file, settings.bodies_file)
        pool = await open_pool(settings.database_url.get_secret_value())
        ha_client = ha or _make_ha(settings)
        accounts = AccountService(
            pool,
            config,
            settings.secret_key.get_secret_value() if settings.secret_key else None,
            portal_session_hours=settings.portal_session_hours,
            app_session_days=settings.app_session_days,
            max_failures=settings.login_max_failures,
            lock_minutes=settings.login_lock_minutes,
        )
        if not accounts.enabled:
            log.warning("未配置 LINGSHU_SECRET_KEY：成员账号与登录不可用")
        chat_backend = chat or _make_chat(settings)
        catalog = load_catalog(settings.catalog_file)
        body_bridge = _make_body_bridge(settings)
        if isinstance(body_bridge, MqttBodyBridge):
            await body_bridge.start()
        app.state.hub = Hub(
            config,
            pool,
            ha_client,
            notifier=notifier,
            approval_ttl_seconds=settings.approval_ttl_seconds,
            tool_timeout_seconds=settings.tool_timeout_seconds,
            accounts=accounts,
            chat=chat_backend,
            timezone=settings.timezone,
            body_bridge=body_bridge,
            catalog=catalog,
        )
        try:
            async with mcp_server.session_manager.run():
                yield
        finally:
            if chat_backend is not None:
                await chat_backend.aclose()
            await body_bridge.aclose()
            await ha_client.aclose()
            await pool.close()

    app = FastAPI(title="lingshu", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None)
    mcp_server = build_mcp_server(app)
    # host 设为非回环地址：SDK 不对非本机部署自动开启 DNS 重绑定保护；Hub 只在内部网络上，且每个请求都要 token
    mcp_starlette = mcp_server.streamable_http_app(
        streamable_http_path="/mcp", stateless_http=True, json_response=True, host="0.0.0.0"
    )

    app_gateway_info: dict[str, Any] | None = None
    if settings.app_gateway_port and settings.app_tls_cert and settings.app_tls_cert.exists():
        from .gateway import fingerprint_of, spki_sha256

        app_gateway_info = {
            "port": settings.app_gateway_port,
            "fingerprint": fingerprint_of(spki_sha256(settings.app_tls_cert.read_bytes())),
        }

    @app.get("/healthz")
    async def healthz(request: Request) -> JSONResponse:
        hub: Hub = request.app.state.hub
        db_ok = True
        try:
            async with hub.pool.connection() as conn:
                await conn.execute("SELECT 1")
        except Exception:
            log.exception("健康检查：数据库不可用")
            db_ok = False
        body = {
            "status": "ok" if db_ok else "degraded",
            "version": __version__,
            "db": "ok" if db_ok else "error",
            "ha": hub.ha.kind,
            "accounts": "enabled" if hub.accounts.enabled else "disabled",
            "chat": hub.chat.kind,
            # 公钥指纹不是机密：运维门户显示它，供手机配对时核对
            "app_gateway": app_gateway_info,
            "config": {
                "members": len(hub.config.policy.members),
                "profiles": len(hub.config.policy.profiles),
                "tools_in_policy": len(hub.config.policy.tools),
                "tools_registered": len(hub.registry),
                "bodies": len(hub.config.bodies.bodies),
            },
        }
        return JSONResponse(body, status_code=200 if db_ok else 503)

    @app.get("/v1/whoami")
    async def whoami(request: Request) -> dict[str, Any]:
        """profile token 或登录会话都可以；以后的家庭 App 登录后用它确认是哪位家人。"""
        identity, session = await authenticate_any(request)
        hub: Hub = request.app.state.hub
        member = hub.config.policy.members.get(identity.member or "")
        body: dict[str, Any] = {
            "profile": identity.profile,
            "member": identity.member,
            "name": member.name if member else None,
            "role": identity.role,
            "trust": identity.trust,
            "system_role": identity.system_role,
            "body": identity.body,
        }
        if session is None:
            body["tools"] = [t.mcp_name for t in hub.visible_tools(identity)]
        else:
            body["session"] = {"id": session.id, "client": session.client, "expires_at": session.expires_at.isoformat()}
        return body

    @app.get("/v1/config")
    async def config_dump(request: Request) -> dict[str, Any]:
        """完整配置：管理员的门户会话，或管理员的 L3 profile。"""
        identity, session = await authenticate_any(request)
        if identity.role != "admin" or identity.trust != "L3" or (session is not None and session.client != "portal"):
            raise HTTPException(403, "forbidden")
        hub: Hub = request.app.state.hub
        return hub.config.model_dump(mode="json")

    app.include_router(admin_router)
    app.include_router(app_router)
    app.mount("/", BearerAuthMiddleware(mcp_starlette, app))
    return app
