from __future__ import annotations

import asyncio
import contextlib
import os
import sys
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest

from xiaojia_hub.config import HubConfig, load_config

ROOT = Path(__file__).resolve().parents[1]
POLICY_FILE = ROOT / "config" / "policy.yaml"
BODIES_FILE = ROOT / "config" / "bodies.yaml"
PG_IMAGE = "postgres:17.12-alpine"
APP_DB_PASSWORD = "test-app-password"
PORTAL_DB_PASSWORD = "test-portal-password"
TEST_SECRET_KEY = "AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8="  # 仅测试用


def pytest_asyncio_loop_factories(config: pytest.Config, item: pytest.Item) -> dict:
    # psycopg 异步连接在 Windows 上需要 SelectorEventLoop
    if sys.platform == "win32":
        return {"selector": asyncio.SelectorEventLoop}
    return {"default": asyncio.new_event_loop}


@pytest.fixture(scope="session")
def config() -> HubConfig:
    """附录 B、C 的配置直接作为测试夹具。"""
    return load_config(POLICY_FILE, BODIES_FILE)


@pytest.fixture(scope="session")
def pg() -> Iterator[dict[str, str]]:
    """起一个临时 PostgreSQL，执行迁移，返回属主与应用账号的连接串。"""
    try:
        from testcontainers.community.postgres import PostgresContainer
    except ImportError:  # pragma: no cover
        if os.environ.get("XIAOJIA_REQUIRE_DB"):
            raise
        pytest.skip("未安装 testcontainers")
    try:
        container = PostgresContainer(
            PG_IMAGE, username="xiaojia_owner", password="test-owner-password", dbname="xiaojia", driver=None
        )
        container.start()
    except Exception as e:  # Docker 未运行
        # CI 里要求数据库用例真跑；启动不了就失败，不要静默跳过
        if os.environ.get("XIAOJIA_REQUIRE_DB"):
            raise
        pytest.skip(f"无法启动 PostgreSQL 容器：{e}")
    try:
        from xiaojia_hub.db import migrate

        owner_url = container.get_connection_url()
        migrate(owner_url, APP_DB_PASSWORD, PORTAL_DB_PASSWORD)
        host, port = container.get_container_host_ip(), container.get_exposed_port(5432)
        app_url = f"postgresql://xiaojia_app:{APP_DB_PASSWORD}@{host}:{port}/xiaojia"
        portal_url = f"postgresql://xiaojia_portal_ro:{PORTAL_DB_PASSWORD}@{host}:{port}/xiaojia"
        yield {"owner_url": owner_url, "app_url": app_url, "portal_url": portal_url}
    finally:
        container.stop()


class RecordingNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def notify(self, member: str, text: str, *, kind: str = "info", title: str | None = None) -> None:
        self.sent.append((member, text))


@pytest.fixture
async def hub_app(pg: dict[str, str]) -> AsyncIterator[dict]:
    """完整的 Hub 应用（假 HA），经 ASGI 直接调用；每个 profile 发一个新 token。"""
    import httpx

    from xiaojia_hub.app import create_app
    from xiaojia_hub.ha import FakeHomeAssistant
    from xiaojia_hub.settings import Settings

    settings = Settings(
        database_url=pg["app_url"], policy_file=POLICY_FILE, bodies_file=BODIES_FILE, secret_key=TEST_SECRET_KEY  # type: ignore[arg-type]
    )
    ha = FakeHomeAssistant()
    notifier = RecordingNotifier()
    app = create_app(settings, ha=ha, notifier=notifier)
    async with running(app):
        hub = app.state.hub
        tokens = {}
        for profile in hub.config.policy.profiles:
            _, tokens[profile] = await hub.tokens.create(profile, note="test")
        transport = httpx.ASGITransport(app=app, client=("10.0.0.9", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://hub") as client:
            yield {"app": app, "hub": hub, "client": client, "tokens": tokens, "ha": ha, "notifier": notifier}


@contextlib.asynccontextmanager
async def running(app: Any) -> AsyncIterator[None]:
    """在单独的任务里跑应用的 lifespan：其中有 anyio 取消域，必须在同一个任务里进入和退出，
    而 pytest 夹具的 setup/teardown 不保证在同一任务。"""
    ready, stop = asyncio.Event(), asyncio.Event()

    async def run_lifespan() -> None:
        async with app.router.lifespan_context(app):
            ready.set()
            await stop.wait()

    task = asyncio.create_task(run_lifespan())
    await asyncio.wait({task, asyncio.create_task(ready.wait())}, return_when=asyncio.FIRST_COMPLETED)
    if task.done():
        task.result()  # 启动失败时抛出原始异常
    try:
        yield
    finally:
        stop.set()
        await task


DEFAULT_PASSWORD = "correct-horse-1"


class Accounts:
    """测试里建账号、算动态口令、登录。每次取码前时钟前进一个时间片，绕开防重放。"""

    def __init__(self, hub_env: dict) -> None:
        self.env = hub_env
        self.hub = hub_env["hub"]
        self.client = hub_env["client"]
        self.t = 1_900_000_000.0
        self.hub.accounts.clock = lambda: self.t
        self.secrets: dict[str, str] = {}

    async def create(self, member: str, username: str, password: str = DEFAULT_PASSWORD) -> str:
        new = await self.hub.accounts.create(member, username, password)
        self.secrets[username] = new.totp_secret
        return new.totp_secret

    def code(self, username: str) -> str:
        from xiaojia_hub.accounts import TOTP_PERIOD, totp_at

        self.t += TOTP_PERIOD
        return totp_at(self.secrets[username], int(self.t // TOTP_PERIOD))

    async def login(
        self, username: str, password: str = DEFAULT_PASSWORD, client: str = "portal", code: str | None = None
    ) -> Any:
        body = {"username": username, "password": password, "totp": code or self.code(username), "client": client}
        return await self.client.post("/v1/auth/login", json=body)

    async def session(self, username: str, client: str = "portal", password: str = DEFAULT_PASSWORD) -> dict[str, str]:
        r = await self.login(username, password=password, client=client)
        assert r.status_code == 200, r.text
        return {"Authorization": f"Bearer {r.json()['token']}"}


def clear_accounts(owner_url: str) -> None:
    import psycopg

    with psycopg.connect(owner_url, autocommit=True) as conn:
        conn.execute("DELETE FROM sessions")
        conn.execute("DELETE FROM accounts")


@pytest.fixture
async def accounts(hub_app: dict, pg: dict[str, str]) -> Accounts:
    clear_accounts(pg["owner_url"])
    return Accounts(hub_app)
