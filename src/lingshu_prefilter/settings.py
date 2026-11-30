"""事件预筛服务的设置。全部从环境变量（前缀 LINGSHU_PREFILTER_）或 .env 读取。"""

from __future__ import annotations

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="LINGSHU_PREFILTER_", env_file=".env", extra="ignore")

    mqtt_url: str = "mqtt://localhost:1883"
    mqtt_username: str | None = None  # 生产 Mosquitto 有 ACL 时用；可覆盖 mqtt_url 里内嵌的账号
    mqtt_password: SecretStr | None = None
    bodies: str = "nursery-01"  # 逗号分隔的 body id；只处理这些身体的事件

    # Hub 的 MCP 入口与 profile token（nursery 低可信度监护人）。hub_url 为空则只打日志不下发（dry-run）。
    hub_url: str | None = None
    hub_token: SecretStr | None = None
    # 调 Hub 失败的退避重试：网络/5xx/非 JSON 响应按次数重试，4xx（被拒）不重试。
    hub_retries: int = 2
    hub_retry_delay_s: float = 1.0

    child_id: str = "baby"
    notify_members: str = "admin,spouse"  # 逗号分隔；持续哭闹时通知这些人

    # 规则阈值
    cry_sustain_count: int = 3  # 窗口内多少次哭声判定为「持续哭闹」
    cry_sustain_window_s: float = 180.0
    notify_cooldown_s: float = 600.0  # 通知后的冷却，避免刷屏
