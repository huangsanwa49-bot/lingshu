"""家庭 App 的局域网入口：HTTPS，只放行 App 用得到的路径。

lingshu的主端口（8080，MCP 与管理接口）只在 Docker 内部网络上；手机经这个入口（默认 8443）连进来。
证书自签，App 首次配对时核对指纹并锁定公钥（SPKI SHA-256），之后只认这把公钥。
"""

from __future__ import annotations

import base64
import contextlib
import datetime as dt
import hashlib
import ipaddress
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

GATEWAY_SCOPE_KEY = "lingshu.gateway"
_EXACT = frozenset({"/healthz", "/v1/auth/login", "/v1/auth/logout"})
_PREFIXES = ("/v1/app/",)
MAX_BODY = 64 * 1024


class AppGateway:
    """包在lingshu应用外面的 ASGI 层：路径白名单、请求体大小上限，并标记请求来自 App 入口。

    与主端口共用同一个应用对象；生命周期由主端口负责，这里不处理 lifespan。
    """

    def __init__(self, app: ASGIApp, fastapi_app):  # type: ignore[no-untyped-def]
        self.app = app
        self.fastapi_app = fastapi_app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return
        path = scope["path"]
        if not (path in _EXACT or path.startswith(_PREFIXES)):
            await JSONResponse({"detail": "not found"}, status_code=404)(scope, receive, send)
            return
        if not hasattr(self.fastapi_app.state, "hub"):
            await JSONResponse({"detail": "starting"}, status_code=503)(scope, receive, send)
            return
        for name, value in scope["headers"]:
            if name == b"content-length" and value.isdigit() and int(value) > MAX_BODY:
                await JSONResponse({"detail": "请求太大"}, status_code=413)(scope, receive, send)
                return
        scope[GATEWAY_SCOPE_KEY] = True
        await self.app(scope, receive, send)


# ---- 证书 ----


def spki_sha256(cert_pem: bytes) -> bytes:
    cert = x509.load_pem_x509_certificate(cert_pem)
    spki = cert.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return hashlib.sha256(spki).digest()


def pin_of(digest: bytes) -> str:
    return "sha256/" + base64.b64encode(digest).decode("ascii")


def fingerprint_of(digest: bytes) -> str:
    """给人核对的短指纹：前 12 字节，4 位一组。App 端用同样算法显示。"""
    h = digest[:12].hex().upper()
    return " ".join(h[i : i + 4] for i in range(0, len(h), 4))


def generate_cert(hosts: list[str], out_dir: Path, days: int = 1825) -> tuple[Path, Path, bytes]:
    """生成 EC P-256 自签证书；hosts 为 IP 或主机名，写进 SAN。返回（证书，私钥，SPKI 摘要）。"""
    key = ec.generate_private_key(ec.SECP256R1())
    sans: list[x509.GeneralName] = []
    for h in hosts:
        try:
            sans.append(x509.IPAddress(ipaddress.ip_address(h)))
        except ValueError:
            sans.append(x509.DNSName(h))
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "lingshu-hub")])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=days))
        .add_extension(x509.SubjectAlternativeName(sans), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(key, hashes.SHA256())
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    cert_path, key_path = out_dir / "app-gateway.crt", out_dir / "app-gateway.key"
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    cert_path.write_bytes(cert_pem)
    key_path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    with contextlib.suppress(OSError):
        key_path.chmod(0o600)
    return cert_path, key_path, spki_sha256(cert_pem)
