"""调用 Hub 的登录与管理接口。每次调用带上管理员的会话 token，门户自己不持有 Hub 密钥。"""

from __future__ import annotations

from typing import Any

import httpx


class HubError(Exception):
    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


class HubClient:
    def __init__(self, base_url: str, *, transport: httpx.AsyncBaseTransport | None = None, timeout: float = 10.0):
        self._client = httpx.AsyncClient(base_url=base_url.rstrip("/"), transport=transport, timeout=timeout)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _request(
        self, method: str, path: str, *, token: str | None = None, json: Any = None, headers: dict[str, str] | None = None
    ) -> Any:
        h = dict(headers or {})
        if token:
            h["Authorization"] = f"Bearer {token}"
        try:
            r = await self._client.request(method, path, json=json, headers=h)
        except httpx.HTTPError as e:
            raise HubError(502, f"连不上lingshu：{type(e).__name__}") from e
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail", r.text)
            except ValueError:
                detail = r.text
            raise HubError(r.status_code, str(detail))
        return r.json()

    # ---- 不需要登录 ----

    async def healthz(self) -> tuple[int, dict[str, Any]]:
        try:
            r = await self._client.get("/healthz")
            return r.status_code, r.json()
        except (httpx.HTTPError, ValueError) as e:
            return 0, {"error": type(e).__name__}

    async def login(self, username: str, password: str, totp: str, *, client_ip: str | None, user_agent: str | None) -> dict:
        # 门户在 Hub 前面，Hub 看到的来源地址是门户容器；把浏览器地址放进 User-Agent 备注里供审计参考
        ua = f"{user_agent or ''} (via portal, browser {client_ip})"[:200]
        return await self._request(
            "POST",
            "/v1/auth/login",
            json={"username": username, "password": password, "totp": totp, "client": "portal"},
            headers={"User-Agent": ua},
        )

    # ---- 需要会话 ----

    async def logout(self, token: str) -> None:
        await self._request("POST", "/v1/auth/logout", token=token)

    async def whoami(self, token: str) -> dict:
        return await self._request("GET", "/v1/whoami", token=token)

    async def config(self, token: str) -> dict:
        return await self._request("GET", "/v1/config", token=token)

    async def tokens(self, token: str) -> list[dict]:
        return await self._request("GET", "/v1/admin/tokens", token=token)

    async def create_token(self, token: str, profile: str, note: str | None) -> dict:
        return await self._request("POST", "/v1/admin/tokens", token=token, json={"profile": profile, "note": note})

    async def revoke_token(self, token: str, token_id: int) -> None:
        await self._request("POST", f"/v1/admin/tokens/{token_id}/revoke", token=token)

    async def accounts(self, token: str) -> list[dict]:
        return await self._request("GET", "/v1/admin/accounts", token=token)

    async def create_account(self, token: str, member: str, username: str, password: str) -> dict:
        return await self._request(
            "POST", "/v1/admin/accounts", token=token, json={"member": member, "username": username, "password": password}
        )

    async def account_action(self, token: str, account_id: int, action: str, body: dict | None = None) -> dict:
        return await self._request("POST", f"/v1/admin/accounts/{account_id}/{action}", token=token, json=body)

    async def sessions(self, token: str) -> list[dict]:
        return await self._request("GET", "/v1/admin/sessions", token=token)

    async def revoke_session(self, token: str, session_id: int) -> None:
        await self._request("POST", f"/v1/admin/sessions/{session_id}/revoke", token=token)
