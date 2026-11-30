"""lingshu-prefilter 入口。"""

from __future__ import annotations

import asyncio
import contextlib
import logging

from .service import Prefilter
from .settings import Settings


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    prefilter = Prefilter(Settings())
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(prefilter.run())
