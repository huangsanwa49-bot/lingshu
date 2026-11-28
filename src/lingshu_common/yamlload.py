"""读取配置文件用的 YAML 加载器。

只把 true/false 当布尔值：PyYAML 默认按 YAML 1.1 把 on/off/yes/no 也转成布尔，
附录 C 的 `on: cry_detected` 会变成键 True。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml


class _YamlLoader(yaml.SafeLoader):
    pass


_YamlLoader.yaml_implicit_resolvers = {
    ch: [(tag, rx) for tag, rx in resolvers if tag != "tag:yaml.org,2002:bool"]
    for ch, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_YamlLoader.add_implicit_resolver(
    "tag:yaml.org,2002:bool", re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"), list("tTfF")
)


def load_yaml(path: Path) -> Any:
    with path.open(encoding="utf-8") as f:
        return yaml.load(f, Loader=_YamlLoader)  # noqa: S506 - SafeLoader 子类
