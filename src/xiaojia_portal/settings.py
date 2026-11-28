from __future__ import annotations

from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import SettingsConfigDict
from xiaojia_common.settings import CommonSettings


class PortalSettings(CommonSettings):
    """环境变量前缀 XIAOJIA_PORTAL_。门户不持有任何 Hub 密钥：管理操作都用管理员登录后的会话去调 Hub。"""

    model_config = SettingsConfigDict(env_prefix="XIAOJIA_PORTAL_", env_file=".env", extra="ignore")

    hub_url: str = "http://hub:8080"
    # 只读账号 xiaojia_portal_ro：只能 SELECT 审计表
    database_url: SecretStr = SecretStr("postgresql://xiaojia_portal_ro@postgres:5432/xiaojia")
    services_file: Path = Path("config/services.yaml")

    loki_url: str | None = None
    loki_service_label: str = "container"  # 按哪个标签区分服务（取决于日志采集端的配置）

    timezone: str = "Asia/Shanghai"
    # auto：请求是 https 时才给 cookie 加 Secure（Tailscale serve 走 https，直接用 IP 访问时是 http）
    cookie_secure: str = "auto"
    probe_timeout_seconds: float = 3.0

    host: str = "0.0.0.0"
    port: int = 8090
    log_level: str = "INFO"
