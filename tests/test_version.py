"""版本号只在一个地方定义：pyproject；三个包的 __version__ 必须与它一致。"""

from __future__ import annotations

import tomllib
from pathlib import Path

import lingshu_common
import lingshu_hub
import lingshu_portal


def test_package_versions_match_pyproject() -> None:
    root = Path(__file__).resolve().parents[1]
    expected = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    assert lingshu_hub.__version__ == expected
    assert lingshu_portal.__version__ == expected
    assert lingshu_common.__version__ == expected
