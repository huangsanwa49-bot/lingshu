"""运维门户：服务端渲染 + htmx。

- 登录：用户名 + 密码 + 动态口令（验证器 App 离线生成，不走短信），转给 Hub 校验；只有管理员能登录门户（Hub 强制）
- 会话：浏览器 cookie 里放 Hub 签发的会话 token（HttpOnly、SameSite=Strict）；每个页面都向 Hub 确认一次
- 管理操作：一律带会话调 Hub 的 /v1/admin 接口，由 Hub 校验并写审计
- 审计查询：用只读数据库账号直接查（只能 SELECT 审计表）
- 防跨站请求：POST 必须带同源的 Origin 或 Referer
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from importlib import resources
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo

import segno
from fastapi import Depends, FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from psycopg_pool import AsyncConnectionPool
from starlette.middleware.base import BaseHTTPMiddleware

from . import __version__
from .auditdb import DECISIONS, EVENTS, STATUSES, AuditDB, AuditFilter
from .charts import compact, hourly_bars
from .hubclient import HubClient, HubError
from .loki import RANGES, Loki, LokiError, build_query
from .probes import load_services, probe_all
from .settings import PortalSettings

log = logging.getLogger(__name__)

COOKIE = "lingshu_portal"
_PKG = resources.files("lingshu_portal")


class NeedLogin(Exception):
    pass


@dataclass(frozen=True)
class Admin:
    token: str
    member: str
    name: str
    session_id: int


class SecurityMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):  # type: ignore[no-untyped-def]
        if request.method not in ("GET", "HEAD", "OPTIONS") and not _same_origin(request):
            return Response("跨站请求被拒绝", status_code=403, media_type="text/plain; charset=utf-8")
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
            "frame-ancestors 'none'; form-action 'self'; base-uri 'none'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        if not request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store"
        return response


def _same_origin(request: Request) -> bool:
    host = request.headers.get("host", "")
    for header in ("origin", "referer"):
        value = request.headers.get(header)
        if value:
            return urlsplit(value).netloc == host
    return False


def _parse_local(value: str | None, tz: ZoneInfo) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value).replace(tzinfo=tz)
    except ValueError:
        return None


def _qr_svg(uri: str) -> str:
    return segno.make(uri, error="m").svg_inline(scale=5, border=2, dark="#0b0b0b", light="#ffffff")


def hub(request: Request) -> HubClient:
    return request.app.state.hub


async def current_admin(request: Request) -> Admin:
    """每个页面都向 Hub 确认一次会话：必须是管理员的门户会话。"""
    token = request.cookies.get(COOKIE)
    if not token:
        raise NeedLogin
    try:
        who = await hub(request).whoami(token)
    except HubError as e:
        if e.status in (401, 403):
            raise NeedLogin from e
        raise
    session = who.get("session") or {}
    if who.get("role") != "admin" or session.get("client") != "portal":
        raise NeedLogin
    return Admin(token, who["member"], who.get("name") or who["member"], session["id"])


# 放在模块级：FastAPI 在模块全局里解析字符串形式的注解
AdminDep = Annotated[Admin, Depends(current_admin)]


def create_app(
    settings: PortalSettings | None = None,
    *,
    hub_transport: Any = None,
    probe_transport: Any = None,
    loki_transport: Any = None,
) -> FastAPI:
    settings = settings or PortalSettings()
    tz = ZoneInfo(settings.timezone)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        pool = AsyncConnectionPool(settings.database_url.get_secret_value(), min_size=1, max_size=4, open=False)
        await pool.open(wait=False)
        app.state.db = AuditDB(pool)
        app.state.hub = HubClient(settings.hub_url, transport=hub_transport)
        app.state.loki = Loki(settings.loki_url, transport=loki_transport) if settings.loki_url else None
        try:
            yield
        finally:
            await app.state.hub.aclose()
            if app.state.loki:
                await app.state.loki.aclose()
            await pool.close()

    app = FastAPI(title="lingshu 运维门户", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(SecurityMiddleware)
    app.mount("/static", StaticFiles(directory=str(Path(str(_PKG / "static")))), name="static")
    templates = Jinja2Templates(directory=str(Path(str(_PKG / "templates"))))

    def localtime(value: Any, fmt: str = "%Y-%m-%d %H:%M:%S") -> str:
        if value is None:
            return ""
        if isinstance(value, str):
            try:
                value = datetime.fromisoformat(value)
            except ValueError:
                return value
        return value.astimezone(tz).strftime(fmt)

    def human_bytes(n: int | None) -> str:
        if n is None:
            return "—"
        size = float(n)
        for unit in ("B", "KB", "MB", "GB"):
            if size < 1024 or unit == "GB":
                return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
            size /= 1024
        return str(n)

    templates.env.filters.update(localtime=localtime, human_bytes=human_bytes, compact=compact)
    templates.env.globals.update(version=__version__)

    @app.exception_handler(NeedLogin)
    async def _need_login(request: Request, exc: NeedLogin) -> Response:
        if request.headers.get("hx-request"):
            return Response(status_code=204, headers={"HX-Redirect": "/login"})
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(COOKIE, path="/")
        return resp

    @app.exception_handler(HubError)
    async def _hub_error(request: Request, exc: HubError) -> Response:
        return templates.TemplateResponse(
            request, "error.html", {"title": "lingshu 出错", "message": exc.detail, "admin": None}, status_code=502
        )

    def page(request: Request, name: str, admin: Admin | None, **ctx: Any) -> HTMLResponse:
        return templates.TemplateResponse(
            request,
            name,
            {"admin": admin, "msg": request.query_params.get("msg"), "err": request.query_params.get("err"), **ctx},
        )

    def back(path: str, *, msg: str | None = None, err: str | None = None) -> RedirectResponse:
        q = urlencode({k: v for k, v in (("msg", msg), ("err", err)) if v})
        return RedirectResponse(f"{path}?{q}" if q else path, status_code=303)

    # ---- 登录 ----

    @app.get("/login", response_class=HTMLResponse)
    async def login_form(request: Request) -> HTMLResponse:
        return page(request, "login.html", None, error=None, username="")

    @app.post("/login")
    async def login(
        request: Request,
        username: Annotated[str, Form(max_length=64)],
        password: Annotated[str, Form(max_length=256)],
        totp: Annotated[str, Form(max_length=16)],
    ) -> Response:
        ip = request.client.host if request.client else None
        try:
            result = await hub(request).login(
                username, password, totp, client_ip=ip, user_agent=request.headers.get("user-agent")
            )
        except HubError as e:
            log.info("门户登录失败 username=%s ip=%s status=%s", username[:32], ip, e.status)
            return page(request, "login.html", None, error=e.detail, username=username)
        log.info("门户登录成功 member=%s ip=%s", result["member"], ip)
        resp = RedirectResponse("/", status_code=303)
        secure = settings.cookie_secure == "true" or (
            settings.cookie_secure == "auto" and request.url.scheme == "https"
        )
        expires = datetime.fromisoformat(result["expires_at"])
        resp.set_cookie(
            COOKIE, result["token"], httponly=True, samesite="strict", secure=secure, path="/", expires=expires
        )
        return resp

    @app.post("/logout")
    async def logout(request: Request) -> Response:
        token = request.cookies.get(COOKIE)
        if token:
            with contextlib.suppress(HubError):
                await hub(request).logout(token)
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(COOKIE, path="/")
        return resp

    # ---- 总览 ----

    async def _services(request: Request) -> list:
        try:
            services = load_services(settings.services_file)
        except Exception as e:  # 配置写错时在页面上提示，不让整页挂掉
            log.exception("services.yaml 无效")
            return [{"error": str(e)}]
        return await probe_all(services, timeout=settings.probe_timeout_seconds, transport=probe_transport)

    @app.get("/", response_class=HTMLResponse)
    async def overview(request: Request, admin: AdminDep) -> HTMLResponse:
        db: AuditDB = request.app.state.db
        health_status, health = await hub(request).healthz()
        o = await db.overview(24)
        chart = hourly_bars(o.hourly, lambda h: h.astimezone(tz).strftime("%H:00"))
        return page(
            request,
            "overview.html",
            admin,
            nav="overview",
            o=o,
            chart=chart,
            health=health,
            health_status=health_status,
            results=await _services(request),
        )

    @app.get("/partials/services", response_class=HTMLResponse)
    async def services_partial(request: Request, admin: AdminDep) -> HTMLResponse:
        return templates.TemplateResponse(request, "_services.html", {"results": await _services(request)})

    # ---- 审计 ----

    @app.get("/audit", response_class=HTMLResponse)
    async def audit(request: Request, admin: AdminDep) -> HTMLResponse:
        db: AuditDB = request.app.state.db
        q = request.query_params
        f = AuditFilter(
            since=_parse_local(q.get("since"), tz),
            until=_parse_local(q.get("until"), tz),
            member=q.get("member") or None,
            profile=q.get("profile") or None,
            event=q.get("event") if q.get("event") in EVENTS else None,
            tool=(q.get("tool") or "").strip()[:64] or None,
            status=q.get("status") if q.get("status") in STATUSES else None,
            decision=q.get("decision") if q.get("decision") in DECISIONS else None,
            request_id=(q.get("request_id") or "").strip()[:64] or None,
            before_id=int(q["before_id"]) if (q.get("before_id") or "").isdigit() else None,
        )
        rows = await db.search(f)
        keep = {k: v for k, v in q.items() if v and k != "before_id"}
        next_url = f"/audit?{urlencode({**keep, 'before_id': rows[-1]['id']})}" if len(rows) == 100 else None
        return page(
            request,
            "audit.html",
            admin,
            nav="audit",
            rows=rows,
            q=q,
            next_url=next_url,
            events=EVENTS,
            statuses=STATUSES,
            decisions=DECISIONS,
            members=await db.distinct("member"),
            profiles=await db.distinct("profile"),
            filtered=bool(keep),
        )

    @app.get("/audit/request/{request_id}", response_class=HTMLResponse)
    async def audit_request(request: Request, request_id: str, admin: AdminDep) -> HTMLResponse:
        rows = await request.app.state.db.request_rows(request_id[:64])
        return page(request, "audit_request.html", admin, nav="audit", rows=rows, request_id=request_id)

    # ---- 成员、账号、会话 ----

    @app.get("/members", response_class=HTMLResponse)
    async def members(request: Request, admin: AdminDep) -> HTMLResponse:
        h = hub(request)
        config = await h.config(admin.token)
        accounts = await h.accounts(admin.token)
        sessions = await h.sessions(admin.token)
        by_member = {a["member"]: a for a in accounts}
        return page(
            request,
            "members.html",
            admin,
            nav="members",
            policy=config["policy"],
            bodies=config["bodies"]["bodies"],
            by_member=by_member,
            accounts=accounts,
            sessions=sessions,
        )

    @app.post("/members/accounts", response_class=HTMLResponse)
    async def create_account(
        request: Request,
        admin: AdminDep,
        member: Annotated[str, Form(max_length=64)],
        username: Annotated[str, Form(max_length=64)],
        password: Annotated[str, Form(max_length=256)],
    ) -> Response:
        try:
            r = await hub(request).create_account(admin.token, member, username, password)
        except HubError as e:
            return back("/members", err=e.detail)
        return page(
            request, "account_secret.html", admin, nav="members", account=r["account"], secret=r["totp_secret"],
            qr=_qr_svg(r["totp_uri"]), action="已创建账号", self_reset=False,
        )  # fmt: skip

    @app.post("/members/accounts/{account_id}/totp", response_class=HTMLResponse)
    async def reset_totp(request: Request, account_id: int, admin: AdminDep) -> Response:
        try:
            r = await hub(request).account_action(admin.token, account_id, "totp")
        except HubError as e:
            return back("/members", err=e.detail)
        return page(
            request, "account_secret.html", admin, nav="members", account=r["account"], secret=r["totp_secret"],
            qr=_qr_svg(r["totp_uri"]), action="已重设动态口令", self_reset=r["account"]["member"] == admin.member,
        )  # fmt: skip

    @app.post("/members/accounts/{account_id}/password")
    async def reset_password(
        request: Request, account_id: int, admin: AdminDep, password: Annotated[str, Form(max_length=256)]
    ) -> Response:
        try:
            await hub(request).account_action(admin.token, account_id, "password", {"password": password})
        except HubError as e:
            return back("/members", err=e.detail)
        return back("/members", msg="已重设密码，该账号的所有会话已注销")

    @app.post("/members/accounts/{account_id}/{action}")
    async def account_action(request: Request, account_id: int, action: str, admin: AdminDep) -> Response:
        labels = {"unlock": "已解锁", "disable": "已停用，并注销了该账号的会话", "enable": "已启用"}
        if action not in labels:
            return back("/members", err="未知操作")
        try:
            await hub(request).account_action(admin.token, account_id, action)
        except HubError as e:
            return back("/members", err=e.detail)
        return back("/members", msg=labels[action])

    @app.post("/members/sessions/{session_id}/revoke")
    async def revoke_session(request: Request, session_id: int, admin: AdminDep) -> Response:
        try:
            await hub(request).revoke_session(admin.token, session_id)
        except HubError as e:
            return back("/members", err=e.detail)
        if session_id == admin.session_id:
            return RedirectResponse("/login", status_code=303)
        return back("/members", msg="已注销该会话")

    # ---- profile token ----

    @app.get("/tokens", response_class=HTMLResponse)
    async def tokens(request: Request, admin: AdminDep) -> HTMLResponse:
        h = hub(request)
        config = await h.config(admin.token)
        return page(
            request, "tokens.html", admin, nav="tokens", tokens=await h.tokens(admin.token),
            profiles=config["policy"]["profiles"],
        )  # fmt: skip

    @app.post("/tokens", response_class=HTMLResponse)
    async def create_token(
        request: Request,
        admin: AdminDep,
        profile: Annotated[str, Form(max_length=64)],
        note: Annotated[str, Form(max_length=200)] = "",
    ) -> Response:
        try:
            r = await hub(request).create_token(admin.token, profile, note or None)
        except HubError as e:
            return back("/tokens", err=e.detail)
        return page(request, "token_issued.html", admin, nav="tokens", issued=r)

    @app.post("/tokens/{token_id}/revoke")
    async def revoke_token(request: Request, token_id: int, admin: AdminDep) -> Response:
        try:
            await hub(request).revoke_token(admin.token, token_id)
        except HubError as e:
            return back("/tokens", err=e.detail)
        return back("/tokens", msg=f"已吊销 token #{token_id}")

    # ---- 日志 ----

    @app.get("/logs", response_class=HTMLResponse)
    async def logs(request: Request, admin: AdminDep) -> HTMLResponse:
        loki: Loki | None = request.app.state.loki
        q = request.query_params
        ctx: dict[str, Any] = {"nav": "logs", "q": q, "ranges": RANGES, "configured": loki is not None}
        if loki is None:
            return page(request, "logs.html", admin, **ctx)
        label = settings.loki_service_label
        ctx["label"] = label
        try:
            ctx["services"] = await loki.label_values(label)
        except LokiError as e:
            ctx["services"], ctx["error"] = [], str(e)
        if q.get("run"):
            rng = q.get("range") if q.get("range") in RANGES else "1h"
            try:
                limit = max(10, min(1000, int(q.get("limit") or 200)))
            except ValueError:
                limit = 200
            try:
                logql = build_query(label, q.get("service") or None, (q.get("contains") or "")[:200] or None, q.get("level") or None)
                ctx["logql"] = logql
                ctx["lines"] = await loki.query(logql, RANGES[rng], limit)
            except LokiError as e:
                ctx["error"] = str(e)
        return page(request, "logs.html", admin, **ctx)

    @app.get("/healthz")
    async def healthz(request: Request) -> Response:
        db_ok = await request.app.state.db.ping()
        body = {"status": "ok" if db_ok else "degraded", "db": "ok" if db_ok else "error", "version": __version__}
        return JSONResponse(body, status_code=200 if db_ok else 503)

    return app
