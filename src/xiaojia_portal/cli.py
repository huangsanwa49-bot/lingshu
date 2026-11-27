"""xiaojia-portal serve"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from .settings import PortalSettings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="xiaojia-portal")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="启动运维门户")
    parser.parse_args(argv)

    import uvicorn

    from .app import create_app

    s = PortalSettings()
    logging.basicConfig(level=s.log_level, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # proxy_headers：经 Tailscale serve 等反向代理时，按 X-Forwarded-Proto 判断 https，决定 cookie 是否加 Secure
    config = uvicorn.Config(
        create_app(s), host=s.host, port=s.port, log_config=None, proxy_headers=True, forwarded_allow_ips="127.0.0.1"
    )
    server = uvicorn.Server(config)
    if sys.platform == "win32":
        asyncio.run(server.serve(), loop_factory=asyncio.SelectorEventLoop)
    else:
        asyncio.run(server.serve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
