"""家庭 App 局域网入口：路径白名单、只签 App 会话、证书与指纹。"""

from __future__ import annotations

import base64
from pathlib import Path

import httpx
import pytest
from cryptography import x509

from lingshu_hub.gateway import AppGateway, fingerprint_of, generate_cert, pin_of, spki_sha256

from .conftest import Accounts


def test_generate_cert_and_pin(tmp_path: Path) -> None:
    cert, key, digest = generate_cert(["192.168.1.10", "lingshu.local"], tmp_path)
    c = x509.load_pem_x509_certificate(cert.read_bytes())
    sans = c.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert {str(x) for x in sans.get_values_for_type(x509.IPAddress)} == {"192.168.1.10"}
    assert sans.get_values_for_type(x509.DNSName) == ["lingshu.local"]
    assert spki_sha256(cert.read_bytes()) == digest and len(digest) == 32
    assert pin_of(digest) == "sha256/" + base64.b64encode(digest).decode()
    fp = fingerprint_of(digest)
    assert len(fp.split(" ")) == 6 and all(len(g) == 4 for g in fp.split(" "))
    assert b"PRIVATE KEY" in key.read_bytes()


@pytest.mark.db
async def test_gateway_only_exposes_app_paths(accounts: Accounts) -> None:
    app = accounts.env["app"]
    transport = httpx.ASGITransport(app=AppGateway(app, app), client=("192.168.1.50", 40000))
    await accounts.create("spouse", "mom")
    async with httpx.AsyncClient(transport=transport, base_url="https://lingshu") as gw:
        for path in ("/mcp", "/v1/admin/tokens", "/v1/config", "/v1/whoami", "/docs", "/"):
            r = await gw.request("POST" if path == "/mcp" else "GET", path)
            assert r.status_code == 404, path
        assert (await gw.get("/healthz")).status_code == 200

        body = {"username": "mom", "password": "correct-horse-1", "totp": accounts.code("mom"), "client": "portal"}
        r = await gw.post("/v1/auth/login", json=body)
        assert r.status_code == 403  # 手机入口不签门户会话
        body.update(client="app", totp=accounts.code("mom"))
        r = await gw.post("/v1/auth/login", json=body)
        assert r.status_code == 200
        h = {"Authorization": f"Bearer {r.json()['token']}"}
        me = await gw.get("/v1/app/me", headers=h)
        assert me.status_code == 200 and me.json()["member"] == "spouse"

        big = await gw.post("/v1/app/chat", headers={**h, "Content-Length": str(10**6)}, content=b"x")
        assert big.status_code == 413
