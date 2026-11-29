from __future__ import annotations

from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import SettingsConfigDict
from lingshu_common.settings import CommonSettings


class Settings(CommonSettings):
    """全部从环境变量（前缀 LINGSHU_）或 .env 读取；密钥不写进代码与配置文件。"""

    model_config = SettingsConfigDict(env_prefix="LINGSHU_", env_file=".env", extra="ignore")

    # 应用账号：对审计表只有 INSERT / SELECT
    database_url: SecretStr = SecretStr("postgresql://lingshu_app@localhost:5432/lingshu")
    policy_file: Path = Path("config/policy.yaml")
    bodies_file: Path = Path("config/bodies.yaml")

    # Home Assistant；ha_url 为空时使用内置的假 HA（开发与测试）
    ha_url: str | None = None
    ha_token: SecretStr | None = None
    ha_timeout_seconds: float = 5.0

    # 加密 TOTP 密钥用的 32 字节密钥（urlsafe base64）。没有它，成员账号与登录不可用
    secret_key: SecretStr | None = None
    portal_session_hours: int = 12
    app_session_days: int = 30
    login_max_failures: int = 5
    login_lock_minutes: int = 15

    # 家庭 App 对话：hermes_url 为空时用模拟回复（Hermes 部署前联调）
    hermes_url: str | None = None
    hermes_api_key: SecretStr | None = None
    chat_timeout_seconds: float = 60.0
    timezone: str = "Asia/Shanghai"

    approval_ttl_seconds: int = 120  # 语音发起的 R3 待确认项有效期（方案 3.2）
    tool_timeout_seconds: float = 10.0

    host: str = "0.0.0.0"
    port: int = 8080
    log_level: str = "INFO"

    # 家庭 App 的局域网 HTTPS 入口；为 0 时不开
    app_gateway_port: int = 0
    app_tls_cert: Path | None = None
    app_tls_key: Path | None = None

    # 身体（智能体分身）：MQTT 与启蒙内容目录
    mqtt_url: str | None = None  # 形如 mqtt://host:1883；为空则身体指令只记录不下发
    mqtt_username: str | None = None
    mqtt_password: SecretStr | None = None
    catalog_file: Path = Path("config/catalog.yaml")


class MigrateSettings(CommonSettings):
    """只给一次性的迁移任务用；Hub 服务进程不持有属主账号。"""

    model_config = SettingsConfigDict(env_prefix="LINGSHU_", env_file=".env", extra="ignore")

    db_owner_url: SecretStr
    app_db_password: SecretStr
    portal_db_password: SecretStr | None = None
