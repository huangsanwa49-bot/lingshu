"""两个应用的设置基类：都从环境变量 / .env 读，且允许 .env 里有别的应用的键。"""

from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class CommonSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
