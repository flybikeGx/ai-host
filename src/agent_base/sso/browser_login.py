"""OSS 代理 + client_code 轮询登录客户端（Relying Party 侧）。

内网链路不再走「平台回调页 + OIDC 授权码 + PKCE」，而是：

1. 平台生成 ``client_code``，把 ``{callback_url}?client_code=…`` 作为 ``redirect_uri``
   拼进 SSO 授权页（``authorize_url``）；
2. 浏览器跳转 SSO 授权页，用户完成认证后 SSO 回跳 CodeAgent CLI 内网固定地址；
3. 平台用 ``clientCode`` + ``redirectUrl``（与授权链接的回跳地址完全一致）POST
   JSON 轮询 ``get_token_url`` 拿 token；
4. 再用 token 调 ``get_user_detail_url`` 取工号/部门/姓名；
5. 上层 ``login_with_identity`` 建号/映射/发会话，成功后 ``succeed()``。

``OssProxyLoginManager`` 本身无状态：进行中的登录持久化到 ``store``（Web 端注入
SQLite，CLI 自检/单测注入内存），因此多 worker / 重启后仍能按 ``client_code`` 恢复，
不再依赖进程级单例的内存字典。
"""
from __future__ import annotations

import ipaddress
import json
import os
import secrets
import sqlite3
import time
import urllib.parse
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx

from .config import (CALLBACK_PATH, DEFAULT_AUTHORIZE_URL, DEFAULT_CLIENT_ID,
                     GET_TOKEN_PATH, GET_USER_DETAIL_PATH, normalize_endpoint)


class LoginStore:
    """进行中登录的持久化抽象；实现方负责跨进程/重启存活。"""

    def put(self, client_code: str, created: float) -> None:  # pragma: no cover - 接口
        raise NotImplementedError

    def get(self, client_code: str) -> dict | None:  # pragma: no cover - 接口
        raise NotImplementedError

    def update(self, client_code: str, **fields) -> None:  # pragma: no cover - 接口
        raise NotImplementedError

    def delete(self, client_code: str) -> None:  # pragma: no cover - 接口
        raise NotImplementedError

    def prune(self, deadline: float) -> None:  # pragma: no cover - 接口
        raise NotImplementedError


_PENDING_FIELDS = ("client_code", "created", "status", "user_id", "error", "identity")


def _blank(client_code: str, created: float) -> dict:
    return {"client_code": client_code, "created": created, "status": "pending",
            "user_id": None, "error": None, "identity": None}


class MemoryLoginStore(LoginStore):
    """单进程内存实现；CLI 自检与单测用。"""

    def __init__(self):
        self._rows: dict[str, dict] = {}

    def put(self, client_code: str, created: float) -> None:
        self._rows[client_code] = _blank(client_code, created)

    def get(self, client_code: str) -> dict | None:
        return self._rows.get(client_code)

    def update(self, client_code: str, **fields) -> None:
        row = self._rows.get(client_code)
        if row is not None:
            row.update(fields)

    def delete(self, client_code: str) -> None:
        self._rows.pop(client_code, None)

    def prune(self, deadline: float) -> None:
        for code in [c for c, row in self._rows.items() if row["created"] < deadline]:
            self._rows.pop(code, None)


class SqliteLoginStore(LoginStore):
    """SQLite 持久化实现；Web 应用注入，规避进程级单例的内存态丢失。"""

    def __init__(self, root: Path):
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = root / "oss_login.sqlite"
        with self.connection() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS oss_login_pending(
                client_code TEXT PRIMARY KEY, created REAL NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', user_id TEXT,
                error TEXT, identity TEXT)""")

    @contextmanager
    def connection(self):
        conn = sqlite3.connect(self.db, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def put(self, client_code: str, created: float) -> None:
        with self.connection() as conn:
            conn.execute("INSERT OR REPLACE INTO oss_login_pending(client_code, created, status)"
                         " VALUES(?,?, 'pending')", (client_code, created))

    def get(self, client_code: str) -> dict | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM oss_login_pending WHERE client_code=?",
                               (client_code,)).fetchone()
        if row is None:
            return None
        record = {key: row[key] for key in _PENDING_FIELDS if key in row.keys()}
        if record.get("identity"):
            record["identity"] = json.loads(record["identity"])
        return record

    def update(self, client_code: str, **fields) -> None:
        data: dict[str, object] = {}
        for key, value in fields.items():
            if key in {"status", "user_id", "error"}:
                data[key] = value
            elif key == "identity":
                data["identity"] = json.dumps(value, ensure_ascii=False) if value is not None else None
        if not data:
            return
        with self.connection() as conn:
            conn.execute(f"UPDATE oss_login_pending SET {','.join(k + '=?' for k in data)}"
                         " WHERE client_code=?", (*data.values(), client_code))

    def delete(self, client_code: str) -> None:
        with self.connection() as conn:
            conn.execute("DELETE FROM oss_login_pending WHERE client_code=?", (client_code,))

    def prune(self, deadline: float) -> None:
        with self.connection() as conn:
            conn.execute("DELETE FROM oss_login_pending WHERE created<?", (deadline,))


@dataclass(frozen=True)
class OssProxyConfig:
    authorize_url: str
    callback_url: str
    get_token_url: str
    get_user_detail_url: str
    client_id: str
    scope: str
    scope_resource: str


def derive_urls(endpoint: str) -> tuple[str, str, str]:
    """由 CodeAgent CLI 代理基址派生 callback/getToken/getUserDetail 固定路径。

    基址会先归一到 ``…/codeAgentPro``，所以 ``https://host``、``https://host/codeAgentPro``
    和历史拼写 ``https://host/codAgentPro`` 都能得到同一组固定路径。
    """
    base = normalize_endpoint(endpoint)
    return (f"{base}{CALLBACK_PATH}", f"{base}{GET_TOKEN_PATH}",
            f"{base}{GET_USER_DETAIL_PATH}")


def _is_loopback(host: str) -> bool:
    host = (host or "").strip("[]").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _is_loopback_url(url: str) -> bool:
    return _is_loopback(urllib.parse.urlsplit(url).hostname or "")


def enterprise_ca_bundle() -> str | None:
    """企业 CA 证书路径：兼容 requests 与 OpenSSL 两套环境变量。"""
    for name in ("REQUESTS_CA_BUNDLE", "SSL_CERT_FILE"):
        value = os.environ.get(name)
        if value and Path(value).expanduser().is_file():
            return str(Path(value).expanduser())
    return None


class OssProxyLoginManager:
    """按 ``client_code`` 隔离的 OSS 代理登录管理器；状态全部落 store。"""

    def __init__(self, *, authorize_url: str, client_id: str, scope: str,
                 scope_resource: str, callback_url: str, get_token_url: str,
                 get_user_detail_url: str, store: LoginStore | None = None,
                 http_transport=None, timeout: float = 10.0, ttl: float = 600.0):
        self.authorize_url = authorize_url.rstrip("/")
        self.client_id = client_id
        self.scope = scope
        self.scope_resource = scope_resource
        self.callback_url = callback_url.rstrip("/")
        self.get_token_url = get_token_url
        self.get_user_detail_url = get_user_detail_url
        self.store = store or MemoryLoginStore()
        self.http_transport = http_transport
        self.timeout = timeout
        self.ttl = ttl

    @classmethod
    def from_oss(cls, oss: dict, *, store: LoginStore | None = None, http_transport=None) -> "OssProxyLoginManager":
        callback_url, get_token_url, get_user_detail_url = derive_urls(oss["endpoint"])
        return cls(
            authorize_url=oss.get("authorize_url") or DEFAULT_AUTHORIZE_URL,
            client_id=oss.get("client_id", DEFAULT_CLIENT_ID),
            scope=oss.get("scope", "1000"), scope_resource=oss.get("scope_resource", "devuc"),
            callback_url=callback_url, get_token_url=get_token_url,
            get_user_detail_url=get_user_detail_url, store=store, http_transport=http_transport)

    def _client(self, *, trust_env: bool, verify=True) -> httpx.Client:
        return httpx.Client(timeout=self.timeout, trust_env=trust_env,
                            transport=self.http_transport, verify=verify)

    def _request(self, method: str, url: str, **kwargs) -> httpx.Response:
        """企业网请求策略：非 loopback 先走系统代理，代理失败再直连 + 企业 CA。

        loopback（本地 mock / 自检）永远直连，避免系统代理把 127.0.0.1 也劫持。
        直连时显式读取 ``REQUESTS_CA_BUNDLE`` / ``SSL_CERT_FILE`` 的内网企业根证书。
        """
        if _is_loopback_url(url):
            with self._client(trust_env=False) as client:
                return client.request(method, url, **kwargs)
        try:
            with self._client(trust_env=True) as client:
                return client.request(method, url, **kwargs)
        except httpx.TransportError:
            with self._client(trust_env=False, verify=enterprise_ca_bundle() or True) as client:
                return client.request(method, url, **kwargs)

    def _redirect_uri(self, client_code: str) -> str:
        """本次登录的回跳地址；授权链接与 getToken 必须使用完全相同的字符串。"""
        return f"{self.callback_url}?client_code={urllib.parse.quote(client_code)}"

    def start(self) -> dict:
        """发起一次登录，返回 ``{client_code, authorize_url, callback_url}``。"""
        self.store.prune(time.time() - self.ttl)
        client_code = secrets.token_urlsafe(24)
        self.store.put(client_code, time.time())
        return {"client_code": client_code,
                "authorize_url": self._authorize_url(client_code),
                "callback_url": self._redirect_uri(client_code)}

    def _authorize_url(self, client_code: str) -> str:
        params = urllib.parse.urlencode({
            "client_id": self.client_id,
            "redirect_uri": self._redirect_uri(client_code),
            "scope": self.scope,
            "response_type": "code",
            "scope_resource": self.scope_resource,
        })
        return f"{self.authorize_url}?{params}"

    def status(self, client_code: str) -> dict:
        pending = self.store.get(client_code)
        if pending is None:
            return {"status": "unknown"}
        if pending["status"] == "authenticated":
            return {"status": "authenticated", "user_id": pending["user_id"]}
        if pending["status"] == "error":
            return {"status": "error", "detail": pending["error"]}
        return {"status": "pending"}

    def exchange(self, client_code: str) -> dict | None:
        """轮询 getToken → getUserDetail，返回身份；尚未回调完成返回 ``None``。

        失败（未知 client_code / token 无效 / 缺工号）抛 ``ValueError``；成功取到的
        身份缓存在 store 里，重复轮询不会再次请求 OSS。
        """
        pending = self.store.get(client_code)
        if pending is None:
            raise ValueError("未知的 client_code")
        if pending["status"] == "authenticated":
            return pending.get("identity") or {}
        if pending["status"] == "error":
            raise ValueError(pending["error"])
        if pending["created"] + self.ttl < time.time():
            self.store.update(client_code, status="error", error="登录已超时，请重试")
            raise ValueError("登录已超时，请重试")
        if pending.get("identity"):
            return pending["identity"]
        token = self._get_token(client_code)
        if token is None:
            return None
        identity = self._get_user_detail(token)
        self.store.update(client_code, identity=identity)
        return identity

    def _get_token(self, client_code: str) -> str | None:
        """POST JSON（``clientCode`` + ``redirectUrl``）换 token。

        ``redirectUrl`` 与授权链接里的回跳地址逐字节一致（都带 ``client_code``
        查询参数）；未授权时 OSS 返回 200 + ``access_token: null``，``None`` 表示
        用户尚未完成登录，调用方应继续轮询而不是把它当成失败。
        """
        try:
            response = self._request("POST", self.get_token_url, json={
                "clientCode": client_code,
                "redirectUrl": self._redirect_uri(client_code),
            })
        except httpx.HTTPError as error:
            raise ValueError(f"OSS getToken 不可达：{type(error).__name__}") from error
        if response.status_code != 200:
            raise ValueError("OSS getToken 失败")
        try:
            payload = response.json() or {}
        except ValueError as error:
            raise ValueError("OSS getToken 响应不是 JSON") from error
        token = payload.get("access_token") or payload.get("token")
        if not token:
            return None  # 用户尚未完成登录 / 尚未授权
        return token

    def _get_user_detail(self, token: str) -> dict:
        try:
            response = self._request("POST", self.get_user_detail_url,
                                     headers={"X-Auth-Token": token})
        except httpx.HTTPError as error:
            raise ValueError(f"OSS 服务不可达：{type(error).__name__}") from error
        if response.status_code != 200:
            raise ValueError("OSS token 无效或已过期")
        data = (response.json() or {}).get("data") or {}
        w3account = data.get("w3account")
        if not w3account:
            raise ValueError("OSS 身份回查缺少工号")
        # 修复：真实内网返回 department（不是 departmentPath）。
        return {"w3account": w3account,
                "department": data.get("department", ""),
                "region": data.get("region", ""),
                "name": data.get("name", ""),
                "attributes_available": True}

    def succeed(self, client_code: str, user_id: str):
        self.store.update(client_code, status="authenticated", user_id=user_id)

    def fail(self, client_code: str, detail: str):
        self.store.update(client_code, status="error", error=detail)
