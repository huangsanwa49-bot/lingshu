from __future__ import annotations

import logging
from importlib import resources

import psycopg
from psycopg import sql
from psycopg_pool import AsyncConnectionPool

log = logging.getLogger(__name__)

APP_ROLE = "xiaojia_app"
PORTAL_RO_ROLE = "xiaojia_portal_ro"


async def open_pool(url: str, *, min_size: int = 1, max_size: int = 8) -> AsyncConnectionPool:
    pool = AsyncConnectionPool(url, min_size=min_size, max_size=max_size, open=False)
    await pool.open(wait=True, timeout=10)
    return pool


def _migration_files() -> list[tuple[str, str]]:
    pkg = resources.files("xiaojia_hub") / "migrations"
    files = sorted((f.name, f.read_text(encoding="utf-8")) for f in pkg.iterdir() if f.name.endswith(".sql"))
    return files


def migrate(owner_url: str, app_password: str, portal_password: str | None = None) -> list[str]:
    """用属主账号执行未应用的迁移，并设置应用账号（及门户只读账号）口令。返回本次应用的文件名。"""
    applied_now: list[str] = []
    with psycopg.connect(owner_url, autocommit=True) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        done = {r[0] for r in conn.execute("SELECT name FROM schema_migrations")}
        for name, body in _migration_files():
            if name in done:
                continue
            with conn.transaction():
                conn.execute(body)  # type: ignore[arg-type]  # 迁移文件是受信任的仓库内容
                conn.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (name,))
            applied_now.append(name)
            log.info("已应用迁移 %s", name)
        # ALTER ROLE 不支持绑定参数，用 sql.Literal 转义
        conn.execute(
            sql.SQL("ALTER ROLE {} LOGIN PASSWORD {}").format(sql.Identifier(APP_ROLE), sql.Literal(app_password))
        )
        if portal_password:
            conn.execute(
                sql.SQL("ALTER ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(PORTAL_RO_ROLE), sql.Literal(portal_password)
                )
            )
    return applied_now
