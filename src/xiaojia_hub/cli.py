"""命令行：xiaojia-hub migrate | serve | check-config | token create/list/revoke"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from .config import load_config
from .settings import MigrateSettings, Settings


def _run(coro_fn):  # type: ignore[no-untyped-def]
    # psycopg 的异步连接在 Windows 上需要 SelectorEventLoop（开发机用）；Linux 上无影响
    if sys.platform == "win32":
        return asyncio.run(coro_fn(), loop_factory=asyncio.SelectorEventLoop)
    return asyncio.run(coro_fn())


async def _audit_cli(audit, action: str, *, status: str = "ok", **detail: object) -> None:
    """CLI 的管理操作也写进同一张审计表（profile 记作 cli），与 HTTP、门户保持一致。"""
    from .audit import AuditRecord

    try:
        await audit.write(AuditRecord(event="admin", profile="cli", status=status, detail={"action": action, **detail}))
    except Exception as e:  # 动作已经完成，审计写不进去只能提示
        print(f"警告：审计写入失败：{e}", file=sys.stderr)


def cmd_migrate(_: argparse.Namespace) -> int:
    from .db import migrate

    s = MigrateSettings()  # type: ignore[call-arg]
    applied = migrate(
        s.db_owner_url.get_secret_value(),
        s.app_db_password.get_secret_value(),
        s.portal_db_password.get_secret_value() if s.portal_db_password else None,
    )
    print("已应用：" + (", ".join(applied) if applied else "无（已是最新）"))
    return 0


def cmd_check_config(_: argparse.Namespace) -> int:
    from fnmatch import fnmatchcase

    from .policy import match_tool
    from .tools import TOOLS

    s = Settings()
    cfg = load_config(s.policy_file, s.bodies_file)
    p = cfg.policy
    print(f"成员 {len(p.members)}，profile {len(p.profiles)}，工具规则 {len(p.tools)}，身体 {len(cfg.bodies.bodies)}")
    print(f"已注册工具 {len(TOOLS)}")

    missing_rules = [t.name for t in TOOLS if match_tool(cfg, t.name) is None]
    unimplemented = [pattern for pattern in p.tools if not any(fnmatchcase(t.name, pattern) for t in TOOLS)]
    if unimplemented:
        print("未实现的工具规则（配置里有、代码里没有）：" + "、".join(unimplemented))
    if missing_rules:
        print("缺少权限规则的工具（默认会被拒绝）：" + "、".join(missing_rules))
        return 1
    return 0


def cmd_serve(_: argparse.Namespace) -> int:
    import uvicorn

    from .app import create_app

    s = Settings()
    logging.basicConfig(level=s.log_level, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    app = create_app(s)
    main = uvicorn.Server(uvicorn.Config(app, host=s.host, port=s.port, log_config=None, access_log=False))
    servers = [main]
    if s.app_gateway_port:
        from .gateway import AppGateway

        if not (s.app_tls_cert and s.app_tls_key and s.app_tls_cert.exists() and s.app_tls_key.exists()):
            raise SystemExit("家庭 App 入口需要 TLS 证书：先运行 xiaojia-hub gen-app-cert --host <迷你主机地址>")
        gw = uvicorn.Server(
            uvicorn.Config(
                AppGateway(app, app),
                host=s.host,
                port=s.app_gateway_port,
                lifespan="off",  # 生命周期由主端口负责
                log_config=None,
                access_log=False,
                ssl_certfile=str(s.app_tls_cert),
                ssl_keyfile=str(s.app_tls_key),
            )
        )
        servers.append(gw)

    async def serve_all() -> None:
        await asyncio.gather(*(srv.serve() for srv in servers))

    _run(serve_all)
    return 0


def cmd_gen_app_cert(args: argparse.Namespace) -> int:
    from pathlib import Path

    from .gateway import fingerprint_of, generate_cert, pin_of

    out = Path(args.out)
    if (out / "app-gateway.key").exists() and not args.force:
        print(f"{out} 下已有证书；更换证书后所有手机都要重新配对。确定要换请加 --force", file=sys.stderr)
        return 1
    cert, key, digest = generate_cert(args.host, out)
    print(f"证书：{cert}\n私钥：{key}（权限 600，不要进 Git）")
    print(f"公钥固定值：{pin_of(digest)}")
    print(f"配对指纹（手机上核对）：{fingerprint_of(digest)}")
    return 0


def cmd_app_pin(_: argparse.Namespace) -> int:
    from .gateway import fingerprint_of, pin_of, spki_sha256

    s = Settings()
    if not s.app_tls_cert or not s.app_tls_cert.exists():
        print("还没有家庭 App 入口证书", file=sys.stderr)
        return 1
    digest = spki_sha256(s.app_tls_cert.read_bytes())
    print(f"公钥固定值：{pin_of(digest)}")
    print(f"配对指纹（手机上核对）：{fingerprint_of(digest)}")
    return 0


def _with_store(fn):  # type: ignore[no-untyped-def]
    async def main() -> int:
        from .audit import AuditLog
        from .db import open_pool
        from .tokens import TokenStore

        s = Settings()
        pool = await open_pool(s.database_url.get_secret_value(), max_size=1)
        try:
            return await fn(TokenStore(pool), s, AuditLog(pool))
        finally:
            await pool.close()

    return _run(main)


def cmd_token_create(args: argparse.Namespace) -> int:
    async def fn(store, s, audit):  # type: ignore[no-untyped-def]
        cfg = load_config(s.policy_file, s.bodies_file)
        if args.profile not in cfg.policy.profiles:
            print(f"profile {args.profile} 不在 policy.yaml 中", file=sys.stderr)
            return 1
        token_id, token = await store.create(args.profile, args.note)
        await _audit_cli(audit, "token.create", token_id=token_id, target_profile=args.profile)
        print(f"id={token_id} profile={args.profile}")
        print(token)
        print("明文 token 只显示这一次，请写进该 profile 的 .env（XIAOJIA_HUB_TOKEN）", file=sys.stderr)
        return 0

    return _with_store(fn)


def cmd_token_list(_: argparse.Namespace) -> int:
    async def fn(store, s, audit):  # type: ignore[no-untyped-def]
        for t in await store.list():
            state = f"已吊销 {t.revoked_at:%Y-%m-%d %H:%M}" if t.revoked_at else "有效"
            print(f"{t.id:>4}  {t.profile:<14} {t.prefix}…  {state}  {t.note or ''}")
        return 0

    return _with_store(fn)


def cmd_token_revoke(args: argparse.Namespace) -> int:
    async def fn(store, s, audit):  # type: ignore[no-untyped-def]
        ok = await store.revoke(args.id)
        await _audit_cli(audit, "token.revoke", status="ok" if ok else "error", token_id=args.id)
        print("已吊销" if ok else "没有这个有效 token")
        return 0 if ok else 1

    return _with_store(fn)


def _with_accounts(fn):  # type: ignore[no-untyped-def]
    async def main() -> int:
        from .accounts import AccountError, AccountService
        from .db import open_pool

        from .audit import AuditLog

        s = Settings()
        cfg = load_config(s.policy_file, s.bodies_file)
        pool = await open_pool(s.database_url.get_secret_value(), max_size=1)
        try:
            svc = AccountService(pool, cfg, s.secret_key.get_secret_value() if s.secret_key else None)
            return await fn(svc, AuditLog(pool))
        except AccountError as e:
            print(f"错误：{e}", file=sys.stderr)
            return 1
        finally:
            await pool.close()

    return _run(main)


def _read_new_password() -> str:
    import getpass

    pw = getpass.getpass("新密码：")
    if pw != getpass.getpass("再输一次："):
        raise SystemExit("两次输入不一致")
    return pw


def _show_totp(uri: str, secret: str) -> None:
    import segno

    print("用手机验证器 App（如 Google Authenticator、Microsoft Authenticator）扫描：", file=sys.stderr)
    segno.make(uri, error="m").terminal(compact=True)
    print(f"或手动输入密钥：{secret}", file=sys.stderr)


def cmd_account_create(args: argparse.Namespace) -> int:
    password = sys.stdin.readline().rstrip("\r\n") if args.password_stdin else _read_new_password()

    async def fn(svc, audit):  # type: ignore[no-untyped-def]
        new = await svc.create(args.member, args.username, password)
        await _audit_cli(audit, "account.create", account_id=new.account.id, target_member=new.account.member)
        print(f"已创建账号 id={new.account.id} 成员={new.account.member} 用户名={new.account.username}")
        _show_totp(new.totp_uri, new.totp_secret)
        return 0

    return _with_accounts(fn)


def cmd_account_list(_: argparse.Namespace) -> int:
    async def fn(svc, audit):  # type: ignore[no-untyped-def]
        for a in await svc.list():
            state = "已停用" if a.disabled_at else ("锁定中" if a.locked_until else "正常")
            print(f"{a.id:>4}  {a.member:<10} {a.username:<16} {state}")
        return 0

    return _with_accounts(fn)


def cmd_account_reset_password(args: argparse.Namespace) -> int:
    password = _read_new_password()

    async def fn(svc, audit):  # type: ignore[no-untyped-def]
        acc = await svc.get_by_username(args.username)
        await svc.reset_password(acc.id, password)
        await _audit_cli(audit, "account.reset_password", account_id=acc.id, target_member=acc.member)
        print("已重设密码，并注销该账号的所有会话")
        return 0

    return _with_accounts(fn)


def cmd_account_reset_totp(args: argparse.Namespace) -> int:
    async def fn(svc, audit):  # type: ignore[no-untyped-def]
        acc = await svc.get_by_username(args.username)
        new = await svc.reset_totp(acc.id)
        await _audit_cli(audit, "account.reset_totp", account_id=acc.id, target_member=acc.member)
        print("已重设动态口令，并注销该账号的所有会话")
        _show_totp(new.totp_uri, new.totp_secret)
        return 0

    return _with_accounts(fn)


def cmd_account_unlock(args: argparse.Namespace) -> int:
    async def fn(svc, audit):  # type: ignore[no-untyped-def]
        acc = await svc.get_by_username(args.username)
        await svc.unlock(acc.id)
        await _audit_cli(audit, "account.unlock", account_id=acc.id, target_member=acc.member)
        print("已解锁")
        return 0

    return _with_accounts(fn)


def cmd_gen_secret_key(_: argparse.Namespace) -> int:
    from .accounts import SecretBox

    print(SecretBox.generate_key())
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="xiaojia-hub")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("migrate", help="用属主账号执行数据库迁移").set_defaults(fn=cmd_migrate)
    sub.add_parser("check-config", help="校验 policy.yaml 与 bodies.yaml").set_defaults(fn=cmd_check_config)
    sub.add_parser("serve", help="启动灵枢系统").set_defaults(fn=cmd_serve)
    tok = sub.add_parser("token", help="管理 profile token").add_subparsers(dest="tcmd", required=True)
    c = tok.add_parser("create")
    c.add_argument("profile")
    c.add_argument("--note")
    c.set_defaults(fn=cmd_token_create)
    tok.add_parser("list").set_defaults(fn=cmd_token_list)
    r = tok.add_parser("revoke")
    r.add_argument("id", type=int)
    r.set_defaults(fn=cmd_token_revoke)

    acc = sub.add_parser("account", help="管理成员登录账号").add_subparsers(dest="acmd", required=True)
    c = acc.add_parser("create", help="为成员创建账号（密码 + 动态口令）")
    c.add_argument("member")
    c.add_argument("username")
    c.add_argument("--password-stdin", action="store_true", help="从标准输入读一行作为密码（脚本用）")
    c.set_defaults(fn=cmd_account_create)
    acc.add_parser("list").set_defaults(fn=cmd_account_list)
    for name, fn, help_text in (
        ("reset-password", cmd_account_reset_password, "重设密码"),
        ("reset-totp", cmd_account_reset_totp, "重设动态口令"),
        ("unlock", cmd_account_unlock, "解除登录锁定"),
    ):
        p = acc.add_parser(name, help=help_text)
        p.add_argument("username")
        p.set_defaults(fn=fn)
    sub.add_parser("gen-secret-key", help="生成 XIAOJIA_SECRET_KEY").set_defaults(fn=cmd_gen_secret_key)
    g = sub.add_parser("gen-app-cert", help="生成家庭 App 入口的自签 TLS 证书")
    g.add_argument("--host", action="append", required=True, help="迷你主机的局域网 IP 或主机名，可写多次")
    g.add_argument("--out", default="data/tls")
    g.add_argument("--force", action="store_true")
    g.set_defaults(fn=cmd_gen_app_cert)
    sub.add_parser("app-pin", help="显示家庭 App 入口证书的配对指纹").set_defaults(fn=cmd_app_pin)

    args = parser.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
