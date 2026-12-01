"""OIDC 依赖方（Relying Party）：浏览器授权码 + PKCE 登录客户端。

对应真实内网链路的 ``browser_login.py``：不再硬编码华为授权地址，而是从
``{endpoint}/.well-known/openid-configuration`` 发现授权/token 端点；每次登录
生成独立的 ``state``/``nonce``/PKCE ``verifier``，并按 ``state`` 隔离进行中的
登录（``BrowserLoginManager`` 是每次登录的状态容器，不是进程级单例）。

流程：``start()`` 返回授权地址 → 用户授权后 OP 302 回跳 redirect_uri（带 code+state）
→ ``resolve(code, state)`` 用 verifier 换 code、验 id_token，并从 userinfo 取回
工号/部门/区域，返回可直接建号的身份；不再回查 CodeAgent CLI。
"""
from __future__ import annotations

import secrets
import time
import urllib.parse
from dataclasses import dataclass

import httpx

from .oidc import b64url_decode, pkce_challenge, pkce_verifier, split_jwt, verify_hs256


@dataclass
class PendingLogin:
    state: str
    nonce: str
    verifier: str
    redirect_uri: str
    created: float
    resolved: str | None = None   # 成功后的 user_id
    error: str | None = None


class BrowserLoginManager:
    """按 ``state`` 隔离的浏览器登录管理器。"""

    def __init__(self, endpoint: str, *, client_id: str, redirect_uri: str,
                 client_secret: str | None = None,
                 discovery_path: str = "/.well-known/openid-configuration",
                 http_transport=None, timeout: float = 10.0, ttl: float = 600.0):
        self.endpoint = endpoint.rstrip("/")
        self.client_id = client_id
        self.redirect_uri = redirect_uri
        self.client_secret = client_secret
        self.discovery_path = discovery_path
        self.http_transport = http_transport
        self.timeout = timeout
        self.ttl = ttl
        self._pending: dict[str, PendingLogin] = {}
        self._discovery: dict | None = None
        self._jwks: dict | None = None

    def _client(self) -> httpx.Client:
        return httpx.Client(timeout=self.timeout, trust_env=False, transport=self.http_transport)

    def discovery(self) -> dict:
        if self._discovery is None:
            try:
                with self._client() as client:
                    response = client.get(f"{self.endpoint}{self.discovery_path}")
            except httpx.HTTPError as error:
                raise ValueError(f"OSS 发现文档不可达：{type(error).__name__}") from error
            if response.status_code != 200:
                raise ValueError("OSS 发现文档不可用")
            self._discovery = response.json()
        return self._discovery

    def _jwks_keys(self) -> list[dict]:
        if self._jwks is None:
            uri = self.discovery().get("jwks_uri")
            if not uri:
                raise ValueError("发现文档缺少 jwks_uri")
            with self._client() as client:
                response = client.get(uri)
            if response.status_code != 200:
                raise ValueError("OSS JWKS 不可用")
            self._jwks = response.json()
        return self._jwks.get("keys", [])

    def _prune(self):
        deadline = time.time() - self.ttl
        for state in [key for key, item in self._pending.items() if item.created < deadline]:
            self._pending.pop(state, None)

    def start(self) -> dict:
        """发起一次登录，返回 ``{state, authorize_url, redirect_uri}``。"""
        self._prune()
        state = secrets.token_urlsafe(24)
        nonce = secrets.token_urlsafe(24)
        verifier = pkce_verifier()
        self._pending[state] = PendingLogin(state=state, nonce=nonce, verifier=verifier,
                                            redirect_uri=self.redirect_uri, created=time.time())
        return {"state": state, "authorize_url": self._authorize_url(state, nonce, verifier),
                "redirect_uri": self.redirect_uri}

    def _authorize_url(self, state: str, nonce: str, verifier: str) -> str:
        endpoint = self.discovery().get("authorization_endpoint")
        if not endpoint:
            raise ValueError("发现文档缺少 authorization_endpoint")
        params = urllib.parse.urlencode({
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "scope": "openid profile",
            "state": state,
            "nonce": nonce,
            "code_challenge": pkce_challenge(verifier),
            "code_challenge_method": "S256",
        })
        return f"{endpoint}?{params}"

    def status(self, state: str) -> dict:
        pending = self._pending.get(state)
        if pending is None:
            return {"status": "unknown"}
        if pending.resolved:
            return {"status": "authenticated", "user_id": pending.resolved}
        if pending.error:
            return {"status": "error", "detail": pending.error}
        return {"status": "pending"}

    def resolve(self, code: str, state: str) -> dict:
        """用 PKCE verifier 换 code，验 id_token，并从 userinfo 取身份。

        返回 ``{sub, w3account, department, region}``：``sub`` 来自 id_token，
        ``w3account`` 优先取 userinfo 的 ``w3account``（缺省回落 ``sub``），
        ``department``/``region``/``name`` 取 userinfo 的同名字段（``departmentPath`` 兼容旧环境）。
        协议失败会记录到该 state 并抛 ``ValueError``；成功则由上层映射/建号并
        调用 ``succeed()``。
        """
        pending = self._pending.get(state)
        if pending is None:
            raise ValueError("未知的登录 state")
        discovery = self.discovery()
        token_endpoint = discovery.get("token_endpoint")
        if not token_endpoint:
            return self._fail(pending, "发现文档缺少 token_endpoint")
        try:
            with self._client() as client:
                response = client.post(token_endpoint, data={
                    "client_id": self.client_id, "grant_type": "authorization_code",
                    "code": code, "redirect_uri": pending.redirect_uri,
                    "code_verifier": pending.verifier,
                })
        except httpx.HTTPError as error:
            return self._fail(pending, f"OSS token 端点不可达：{type(error).__name__}")
        if response.status_code != 200:
            return self._fail(pending, "code 交换失败：授权码无效或已过期")
        tokens = response.json()
        if "access_token" not in tokens or "id_token" not in tokens:
            return self._fail(pending, "token 端点响应缺少 access_token/id_token")
        try:
            claims = self._verify_id_token(tokens["id_token"], pending, discovery["issuer"])
        except ValueError as error:
            return self._fail(pending, str(error))
        userinfo = self._userinfo(tokens["access_token"])
        sub = claims["sub"]
        attributes = {**claims, **(userinfo or {})}
        return {"sub": sub,
                "w3account": attributes.get("w3account") or sub,
                # 真实内网返回 department；departmentPath 作为旧环境兼容回落。
                "department": attributes.get("department") or attributes.get("departmentPath") or "",
                "region": attributes.get("region", ""),
                "name": attributes.get("name", ""),
                "attributes": attributes,
                # 区分「userinfo 取失败」与「取到了但没有部门」。
                "attributes_available": userinfo is not None}

    def _userinfo(self, access_token: str) -> dict | None:
        """凭 access_token 取回 OIDC userinfo；失败返回 ``None``（区别于空响应）。"""
        uri = self.discovery().get("userinfo_endpoint")
        if not uri:
            return None
        try:
            with self._client() as client:
                response = client.get(uri, headers={"Authorization": f"Bearer {access_token}"})
        except httpx.HTTPError:
            return None
        if response.status_code != 200:
            return None
        try:
            payload = response.json()
        except ValueError:
            return None
        return payload if isinstance(payload, dict) else None

    def _verify_id_token(self, id_token: str, pending: PendingLogin, issuer: str) -> dict:
        header = split_jwt(id_token)[0]
        key = next((item for item in self._jwks_keys() if item.get("kid") == header.get("kid")), None)
        if key is None:
            raise ValueError("JWKS 缺少匹配的 kid")
        if key.get("kty") != "oct":
            raise ValueError("不支持的 JWK 类型")
        return verify_hs256(id_token, b64url_decode(key["k"]), iss=issuer,
                            aud=self.client_id, nonce=pending.nonce)

    def _fail(self, pending: PendingLogin, detail: str):
        pending.error = detail
        raise ValueError(detail)

    def succeed(self, state: str, user_id: str):
        pending = self._pending.get(state)
        if pending is not None:
            pending.resolved = user_id

    def fail(self, state: str, detail: str):
        pending = self._pending.get(state)
        if pending is not None:
            pending.error = detail
