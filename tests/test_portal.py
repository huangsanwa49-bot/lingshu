"""运维门户：登录、权限、页面、管理操作、跨站防护、只读数据库账号。"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import psycopg
import pytest

from lingshu_portal.app import COOKIE, create_app
from lingshu_portal.charts import hourly_bars, nice_max
from lingshu_portal.loki import LokiError, build_query, logql_string
from lingshu_portal.settings import PortalSettings

from .conftest import Accounts, clear_accounts, running

ORIGIN = {"Origin": "http://portal"}


# ---- 纯函数 ----


def test_hourly_bars_geometry() -> None:
    now = datetime(2026, 11, 25, 12, tzinfo=UTC)
    series = [(now - timedelta(hours=23 - i), v) for i, v in enumerate([0] * 20 + [3, 40, 1, 7])]
    chart = hourly_bars(series, lambda h: h.strftime("%H:00"))
    assert len(chart.bars) == 24 and chart.total == 51 and chart.peak == 40
    assert all(b.w <= 24 for b in chart.bars)
    assert chart.bars[0].path == ""  # 零值不画柱
    assert chart.bars[21].h == pytest.approx(chart.plot_bottom - chart.plot_top)  # 40 是刻度顶
    assert chart.bars[22].h >= 2  # 很小的非零值也看得见
    assert "Q" in chart.bars[21].path  # 顶端圆角
    assert [t.label for t in chart.ticks] == ["0", "10", "20", "30", "40"]


def test_nice_max() -> None:
    assert [nice_max(v) for v in (0, 3, 7, 13, 40, 99, 1234)] == [4, 4, 8, 20, 40, 100, 2000]


def test_logql_escaping() -> None:
    assert logql_string('a"b\\c') == '"a\\"b\\\\c"'
    assert build_query("container", "hub", 'x" } |= "y') == '{container="hub"} |= "x\\" } |= \\"y"'
    assert build_query("container", None, None) == '{container=~".+"}'
    with pytest.raises(LokiError):
        build_query('bad"label', None, None)


# ---- 夹具 ----


def _probe_handler(request: httpx.Request) -> httpx.Response:
    if request.url.host == "probe-ok":
        return httpx.Response(200, json={"status": "ok"})
    return httpx.Response(500)


def _loki_handler(request: httpx.Request) -> httpx.Response:
    if request.url.path.startswith("/loki/api/v1/label/container/values"):
        return httpx.Response(200, json={"status": "success", "data": ["hub", "portal"]})
    if request.url.path == "/loki/api/v1/query_range":
        ts = str(int(datetime(2026, 11, 25, 4, tzinfo=UTC).timestamp() * 1e9))
        stream = {"stream": {"container": "hub"}, "values": [[ts, "INFO lingshu.audit <script>x</script>"]]}
        return httpx.Response(200, json={"status": "success", "data": {"resultType": "streams", "result": [stream]}})
    return httpx.Response(404)


@pytest.fixture
async def portal(hub_app: dict, pg: dict[str, str], tmp_path: Path) -> AsyncIterator[dict]:
    clear_accounts(pg["owner_url"])
    accounts = Accounts(hub_app)
    await accounts.create("admin", "dad")
    await accounts.create("spouse", "mom")

    services = tmp_path / "services.yaml"
    services.write_text(
        "services:\n"
        "  - {name: 假 Hub, group: 中枢, kind: http, url: 'http://probe-ok/healthz'}\n"
        "  - {name: 坏服务, group: 中枢, kind: http, url: 'http://probe-bad/'}\n"
        "  - {name: 关着的端口, group: 笔记本, kind: tcp, host: 127.0.0.1, port: 1}\n"
        "  - {name: 还没部署, kind: tcp, host: x, port: 1, enabled: false, note: 以后再说}\n",
        encoding="utf-8",
    )
    settings = PortalSettings(
        hub_url="http://hub",
        database_url=pg["portal_url"],  # type: ignore[arg-type]
        services_file=services,
        loki_url="http://loki:3100",
        probe_timeout_seconds=1.0,
    )
    app = create_app(
        settings,
        hub_transport=httpx.ASGITransport(app=hub_app["app"], client=("172.30.0.5", 40000)),
        probe_transport=httpx.MockTransport(_probe_handler),
        loki_transport=httpx.MockTransport(_loki_handler),
    )
    async with running(app):
        transport = httpx.ASGITransport(app=app, client=("100.64.0.7", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://portal") as client:
            yield {"client": client, "accounts": accounts, "hub": hub_app, "app": app}


async def login(env: dict, username: str = "dad", password: str = "correct-horse-1") -> httpx.Response:
    form = {"username": username, "password": password, "totp": env["accounts"].code(username)}
    return await env["client"].post("/login", data=form, headers=ORIGIN)


# ---- 登录与权限 ----

pytestmark = pytest.mark.db


async def test_pages_require_login(portal: dict) -> None:
    c = portal["client"]
    for path in ("/", "/audit", "/members", "/tokens", "/logs"):
        r = await c.get(path)
        assert r.status_code == 303 and r.headers["location"] == "/login", path
    r = await c.get("/partials/services", headers={"HX-Request": "true"})
    assert r.status_code == 204 and r.headers["HX-Redirect"] == "/login"


async def test_login_page_and_failed_login(portal: dict) -> None:
    c = portal["client"]
    r = await c.get("/login")
    assert r.status_code == 200 and "动态口令" in r.text and "不发短信" in r.text
    assert "default-src 'self'" in r.headers["content-security-policy"]
    r = await login(portal, password="wrong-password")
    assert r.status_code == 200 and "用户名、密码或动态口令错误" in r.text
    assert COOKIE not in r.cookies


async def test_family_member_cannot_log_into_portal(portal: dict) -> None:
    r = await login(portal, "mom")
    assert r.status_code == 200 and "只允许管理员" in r.text


async def test_admin_login_sets_strict_cookie(portal: dict) -> None:
    r = await login(portal)
    assert r.status_code == 303 and r.headers["location"] == "/"
    cookie = r.headers["set-cookie"]
    assert f"{COOKIE}=lss_" in cookie and "HttpOnly" in cookie and "SameSite=strict" in cookie
    assert "Secure" not in cookie  # http 访问时不加，否则浏览器不回传
    r = await portal["client"].get("/")
    assert r.status_code == 200 and "总览" in r.text and "你的名字" in r.text


async def test_forged_cookie_rejected(portal: dict) -> None:
    c = portal["client"]
    c.cookies.set(COOKIE, "lss_forged")
    assert (await c.get("/")).status_code == 303
    # 家庭 App 的会话不能当门户会话用
    app_login = await portal["hub"]["client"].post(
        "/v1/auth/login",
        json={"username": "dad", "password": "correct-horse-1", "totp": portal["accounts"].code("dad"), "client": "app"},
    )
    c.cookies.set(COOKIE, app_login.json()["token"])
    assert (await c.get("/")).status_code == 303


async def test_logout(portal: dict) -> None:
    await login(portal)
    c = portal["client"]
    r = await c.post("/logout", headers=ORIGIN)
    assert r.status_code == 303
    assert (await c.get("/")).status_code == 303


async def test_post_requires_same_origin(portal: dict) -> None:
    await login(portal)
    c = portal["client"]
    for headers in ({}, {"Origin": "http://evil.example"}, {"Referer": "http://evil.example/x"}):
        r = await c.post("/tokens", data={"profile": "guest"}, headers=headers)
        assert r.status_code == 403, headers
    r = await c.post("/tokens", data={"profile": "guest"}, headers={"Referer": "http://portal/tokens"})
    assert r.status_code == 200


# ---- 总览 ----


async def test_overview_shows_services_kpis_and_chart(portal: dict) -> None:
    hub_env = portal["hub"]
    # 制造一点审计：一次成功、一次拒绝
    for profile, tool in (("admin", "ha_light_turn_on"), ("guest", "ha_lock_unlock")):
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": {"entity_id": "light.bedroom" if "light" in tool else "lock.front_door"}}}
        await hub_env["client"].post(
            "/mcp", json=body,
            headers={"Authorization": f"Bearer {hub_env['tokens'][profile]}", "Accept": "application/json, text/event-stream"},
        )  # fmt: skip
    await login(portal)
    r = await portal["client"].get("/")
    html = r.text
    assert r.status_code == 200
    for text in ("假 Hub", "坏服务", "关着的端口", "还没部署", "以后再说", "HTTP 500", "工具调用", "权限拒绝", "访客只能使用 R0 工具"):
        assert text in html, text
    assert html.count("✓</span> 正常") >= 2  # Hub 自身 + 假 Hub
    assert "✕</span> 离线" in html and "!</span> 异常" in html and "未启用" in html
    assert '<path class="bar"' in html and "表格视图" in html

    r = await portal["client"].get("/partials/services", headers={"HX-Request": "true"})
    assert r.status_code == 200 and 'hx-trigger="every 30s"' in r.text and "<html" not in r.text


# ---- 审计 ----


async def test_audit_search_and_request_detail(portal: dict) -> None:
    hub_env = portal["hub"]
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "ha_light_turn_on", "arguments": {"entity_id": "light.living_room"}}}
    await hub_env["client"].post(
        "/mcp", json=body,
        headers={"Authorization": f"Bearer {hub_env['tokens']['admin']}", "Accept": "application/json, text/event-stream"},
    )  # fmt: skip
    await login(portal)
    c = portal["client"]
    r = await c.get("/audit", params={"tool": "ha.light", "member": "admin"})
    assert r.status_code == 200 and "ha.light.turn_on" in r.text and "清除筛选" in r.text
    request_id = re.search(r'/audit/request/([0-9a-f-]{36})', r.text).group(1)  # type: ignore[union-attr]
    r = await c.get(f"/audit/request/{request_id}")
    assert r.status_code == 200 and "light.living_room" in r.text and "执行结果" in r.text

    r = await c.get("/audit", params={"tool": "%", "status": "nonsense"})  # 通配符被转义、非法值被忽略
    assert r.status_code == 200 and "没有符合条件的记录" in r.text

    r = await c.get("/audit", params={"event": "login", "status": "ok"})
    assert r.status_code == 200 and "登录成功" in r.text


async def test_portal_db_account_is_read_only(pg: dict[str, str]) -> None:
    with psycopg.connect(pg["portal_url"], autocommit=True) as conn:
        conn.execute("SELECT count(*) FROM audit_log")
        for stmt in (
            "SELECT * FROM api_tokens",
            "SELECT * FROM accounts",
            "SELECT * FROM sessions",
            "INSERT INTO audit_log (request_id, event) VALUES (gen_random_uuid(), 'x')",
            "DELETE FROM audit_log",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(stmt)


# ---- 成员与 token ----


async def test_issue_and_revoke_token_through_portal(portal: dict) -> None:
    await login(portal)
    c, hub_client = portal["client"], portal["hub"]["client"]
    r = await c.post("/tokens", data={"profile": "household", "note": "客厅音箱"}, headers=ORIGIN)
    assert r.status_code == 200 and "只显示这一次" in r.text
    token = re.search(r"LINGSHU_HUB_TOKEN=(lsh_[A-Za-z0-9_-]+)", r.text).group(1)  # type: ignore[union-attr]
    who = await hub_client.get("/v1/whoami", headers={"Authorization": f"Bearer {token}"})
    assert who.json()["profile"] == "household"

    page = (await c.get("/tokens")).text
    assert "客厅音箱" in page and token not in page
    token_id = max(int(x) for x in re.findall(r"/tokens/(\d+)/revoke", page))
    r = await c.post(f"/tokens/{token_id}/revoke", headers=ORIGIN)
    assert r.status_code == 303 and "msg=" in r.headers["location"]
    assert (await hub_client.get("/v1/whoami", headers={"Authorization": f"Bearer {token}"})).status_code == 401


async def test_members_page_and_account_lifecycle(portal: dict, pg: dict[str, str]) -> None:
    # 换成只有管理员有账号的状态，在门户里给配偶建账号
    clear_accounts(pg["owner_url"])
    await portal["accounts"].create("admin", "dad")
    await login(portal)
    c = portal["client"]
    page = (await c.get("/members")).text
    for text in ("lingshu", "宝宝名字", "监护对象", "admin-voice", "婴儿房终端", "新建账号", "运维门户"):
        assert text in page, text

    r = await c.post("/members/accounts", data={"member": "spouse", "username": "mom", "password": "mom-password-1"}, headers=ORIGIN)
    assert r.status_code == 200 and "<svg" in r.text and "只显示这一次" in r.text
    secret = re.search(r'select-all">([A-Z2-7]{32})<', r.text).group(1)  # type: ignore[union-attr]
    portal["accounts"].secrets["mom"] = secret

    r = await c.post("/members/accounts", data={"member": "spouse", "username": "x2", "password": "mom-password-1"}, headers=ORIGIN)
    assert r.status_code == 303 and "err=" in r.headers["location"]

    accounts = await portal["hub"]["hub"].accounts.list()
    mom = next(a for a in accounts if a.username == "mom")
    r = await c.post(f"/members/accounts/{mom.id}/password", data={"password": "short"}, headers=ORIGIN)
    assert "err=" in r.headers["location"]
    r = await c.post(f"/members/accounts/{mom.id}/disable", headers=ORIGIN)
    assert "msg=" in r.headers["location"]
    assert "已停用" in (await c.get("/members")).text
    r = await c.post(f"/members/accounts/{mom.id}/bogus", headers=ORIGIN)
    assert "err=" in r.headers["location"]


async def test_revoking_own_session_logs_out(portal: dict) -> None:
    await login(portal)
    c = portal["client"]
    sessions = await portal["hub"]["hub"].accounts.list_sessions()
    mine = sessions[0]
    r = await c.post(f"/members/sessions/{mine.id}/revoke", headers=ORIGIN)
    assert r.headers["location"] == "/login"
    assert (await c.get("/")).status_code == 303


# ---- 日志 ----


async def test_logs_page_queries_loki_and_escapes_output(portal: dict) -> None:
    await login(portal)
    c = portal["client"]
    r = await c.get("/logs")
    assert r.status_code == 200 and ">hub</option>" in r.text and ">portal</option>" in r.text
    r = await c.get("/logs", params={"run": "1", "service": "hub", "contains": "audit", "range": "6h"})
    assert r.status_code == 200
    assert "&lt;script&gt;x&lt;/script&gt;" in r.text and "<script>x</script>" not in r.text
    assert '{container="hub"} |= "audit"' in r.text.replace("&#34;", '"')


async def test_logs_page_without_loki(portal: dict) -> None:
    portal["app"].state.loki = None
    await login(portal)
    r = await portal["client"].get("/logs")
    assert "还没有配置 Loki" in r.text


async def test_portal_healthz(portal: dict) -> None:
    r = await portal["client"].get("/healthz")
    assert r.status_code == 200 and json.loads(r.text)["db"] == "ok"
