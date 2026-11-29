"""启蒙内容目录：儿歌、诗歌、英语、白噪音、故事等。

内容当数据管理：加一条内容/一个节目，就是在 catalog.yaml 里加条目并放音频文件，
不改任何代码。kind 是自由字符串，首批约定这些类型名，后续可任意扩展。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from lingshu_common.yamlload import load_yaml

log = logging.getLogger(__name__)


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Track(_Strict):
    id: str
    kind: str  # 自由扩展：lullaby / nursery_rhyme / poetry / english / white_noise / story / nature_sound ...
    title: str
    lang: str = "zh"
    file: str  # 本体 audio 目录下的相对路径；产品化前须核实授权
    duration_s: int | None = None
    age_min_months: int = 0
    tags: list[str] = Field(default_factory=list)
    source: str | None = None  # 出处/版权标注


class Program(_Strict):
    id: str
    name: str
    description: str | None = None
    age_min_months: int = 0
    tracks: list[str] = Field(default_factory=list)  # 有序曲目 id


class Catalog(_Strict):
    tracks: dict[str, Track] = Field(default_factory=dict)
    programs: dict[str, Program] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _fill_ids(cls, data: Any) -> Any:
        """catalog.yaml 里条目的 id 就是字典的键，回填到条目里，省得手写两遍。"""
        if isinstance(data, dict):
            for kind in ("tracks", "programs"):
                items = data.get(kind)
                if isinstance(items, dict):
                    for key, item in items.items():
                        if isinstance(item, dict) and "id" not in item:
                            item["id"] = key
        return data

    @model_validator(mode="after")
    def _cross_refs(self) -> Catalog:
        missing = sorted({t for p in self.programs.values() for t in p.tracks if t not in self.tracks})
        if missing:
            raise ValueError(f"节目引用了目录里不存在的曲目 {missing}")
        return self


def load_catalog(path: Path) -> Catalog:
    """内容目录是可选数据：文件缺失时返回空目录，不阻塞 Hub 启动。"""
    if not path.exists():
        log.warning("内容目录 %s 不存在，使用空目录", path)
        return Catalog()
    return Catalog.model_validate(load_yaml(path) or {})
