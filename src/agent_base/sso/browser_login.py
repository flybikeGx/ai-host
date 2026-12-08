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

import hashlib
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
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


_CA_ENV_VARS = ("REQUESTS_CA_BUNDLE", "SSL_CERT_FILE")
_CA_BUNDLE_CACHE_VERSION = 1
_CA_BUNDLE_CACHE: dict[tuple, str | None] = {}
_SSL_CONTEXT_CACHE: dict[tuple[str, int], ssl.SSLContext] = {}
_CA_BUNDLE_LOCK = threading.Lock()
_PEM_PATTERN = re.compile(
    r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", re.DOTALL)

# 常见 Linux 发行版的系统根证书合并文件；按优先级尝试。
LINUX_CA_FILES = (
    "/etc/ssl/certs/ca-certificates.crt",
    "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem",
    "/etc/pki/tls/certs/ca-bundle.crt",
    "/etc/ssl/ca-bundle.pem",
    "/etc/ssl/cert.pem",
)


def _pem_blocks(text: str) -> list[str]:
    return [match.group(0).strip() + "\n" for match in _PEM_PATTERN.finditer(text or "")]


def _certifi_pem_blocks() -> list[str]:
    try:
        import certifi

        return _pem_blocks(Path(certifi.where()).read_text(
            encoding="ascii", errors="ignore"))
    except (ImportError, OSError):
        return []


def _pem_blocks_from_windows() -> list[str]:
    """导出 Windows 证书存储（ROOT/CA）中的证书为 PEM。"""
    if not hasattr(ssl, "enum_certificates"):
        return []
    blocks: list[str] = []
    for store in ("ROOT", "CA"):
        try:
            certificates = ssl.enum_certificates(store)
        except (OSError, ValueError):
            continue
        for cert, _encoding, _trust in certificates:
            try:
                blocks.append(ssl.DER_cert_to_PEM_cert(cert))
            except (TypeError, ValueError):
                # 个别存储项已经是 PEM 文本。
                if isinstance(cert, bytes):
                    blocks.extend(_pem_blocks(cert.decode("ascii", errors="ignore")))
    return blocks


def _pem_blocks_from_macos() -> list[str]:
    """用 ``security`` 导出 macOS 系统/默认钥匙串中的证书为 PEM。"""
    commands = (
        ["/usr/bin/security", "find-certificate", "-a", "-p",
         "/System/Library/Keychains/SystemRootCertificates.keychain"],
        ["/usr/bin/security", "find-certificate", "-a", "-p"],
    )
    blocks: list[str] = []
    for command in commands:
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            continue
        if result.returncode == 0:
            blocks.extend(_pem_blocks(result.stdout))
    return blocks


def _pem_blocks_from_linux() -> list[str]:
    """读取 Linux 发行版维护的系统根证书包。"""
    for filename in LINUX_CA_FILES:
        path = Path(filename)
        try:
            if path.is_file():
                return _pem_blocks(path.read_text(encoding="ascii", errors="ignore"))
        except OSError:
            continue
    return []


def _platform_pem_blocks() -> list[str]:
    if sys.platform == "win32":
        return _pem_blocks_from_windows()
    if sys.platform == "darwin":
        return _pem_blocks_from_macos()
    return _pem_blocks_from_linux()


def _ca_cache_dir() -> Path:
    return Path(tempfile.gettempdir()) / "agent-base-ca"


def _merged_bundle_path() -> str | None:
    """把 certifi 与当前平台系统证书存储合并成去重后的 PEM，并按内容寻址缓存。"""
    blocks = _certifi_pem_blocks() + _platform_pem_blocks()
    unique: list[str] = []
    seen: set[str] = set()
    for block in blocks:
        normalized = "".join(block.split())
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        unique.append(block.strip() + "\n")
    if not unique:
        return None
    content = "".join(unique)
    digest = hashlib.sha256(content.encode("ascii", errors="ignore")).hexdigest()[:16]
    directory = _ca_cache_dir()
    target = directory / f"ca-bundle-{sys.platform}-{digest}.pem"
    try:
        if target.is_file() and target.stat().st_size > 0:
            return str(target)
    except OSError:
        pass
    temporary = None
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        temporary.write_text(content, encoding="ascii", errors="ignore")
        os.replace(temporary, target)
    except OSError:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
        # 另一个进程可能已经写好同一份内容。
        try:
            if target.is_file() and target.stat().st_size > 0:
                return str(target)
        except OSError:
            pass
        return None
    return str(target)


def _ssl_verify():
    """把企业 CA PEM 转成 httpx 的 SSLContext（带进程内缓存）。"""
    bundle = enterprise_ca_bundle()
    if not bundle:
        return True
    try:
        key = (bundle, Path(bundle).stat().st_mtime_ns)
    except OSError:
        return True
    with _CA_BUNDLE_LOCK:
        context = _SSL_CONTEXT_CACHE.get(key)
        if context is None:
            context = ssl.create_default_context(cafile=bundle)
            _SSL_CONTEXT_CACHE[key] = context
        return context


def enterprise_ca_bundle() -> str | None:
    """企业 CA 证书路径，供 httpx/OpenSSL 校验内网 HTTPS。

    优先级：``REQUESTS_CA_BUNDLE`` → ``SSL_CERT_FILE`` → 系统证书存储。系统证书
    存储按平台处理：Windows 导出 ROOT/CA 存储、macOS 导出 Keychain、Linux 读取
    发行版 CA bundle；再与 certifi 合并成 PEM 并缓存，解决企业根证书只装在
    操作系统里、certifi/httpx 不认的问题。返回 ``None`` 表示没有可用证书源。
    """
    for name in _CA_ENV_VARS:
        value = os.environ.get(name)
        if not value:
            continue
        path = Path(value).expanduser()
        if path.is_file():
            return str(path)
    key = (_CA_BUNDLE_CACHE_VERSION, sys.platform,
           tuple(os.environ.get(name, "") for name in _CA_ENV_VARS))
    with _CA_BUNDLE_LOCK:
        if key not in _CA_BUNDLE_CACHE:
            _CA_BUNDLE_CACHE[key] = _merged_bundle_path()
        return _CA_BUNDLE_CACHE[key]


class OssProxyLoginManager:
    """按 ``client_code`` 隔离的 OSS 代理登录管理器；状态全部落 store。"""

    def __init__(self, *, authorize_url: str, client_id: str, scope: str,
                 scope_resource: str, callback_url: str, get_token_url: str,
                 get_user_detail_url: str, store: LoginStore | None = None,
                 http_transport=None, timeout: float = 10.0, ttl: float = 600.0,
                 enricher=None):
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
        self.enricher = enricher

    @classmethod
    def from_oss(cls, oss: dict, *, store: LoginStore | None = None, http_transport=None,
                 enricher=None) -> "OssProxyLoginManager":
        callback_url, get_token_url, get_user_detail_url = derive_urls(oss["endpoint"])
        return cls(
            authorize_url=oss.get("authorize_url") or DEFAULT_AUTHORIZE_URL,
            client_id=oss.get("client_id", DEFAULT_CLIENT_ID),
            scope=oss.get("scope", "1000"), scope_resource=oss.get("scope_resource", "devuc"),
            callback_url=callback_url, get_token_url=get_token_url,
            get_user_detail_url=get_user_detail_url, store=store, http_transport=http_transport,
            enricher=enricher)

    def _client(self, *, trust_env: bool, verify=True) -> httpx.Client:
        return httpx.Client(timeout=self.timeout, trust_env=trust_env,
                            transport=self.http_transport, verify=verify)

    def _request(self, method: str, url: str, **kwargs) -> httpx.Response:
        """企业网请求策略：非 loopback 先走系统代理，代理失败再直连。

        loopback（本地 mock / 自检）永远直连，避免系统代理把 127.0.0.1 也劫持。
        两次尝试都显式使用 ``enterprise_ca_bundle()``：环境变量优先，否则使用
        certifi + 系统证书存储合并出的企业 CA，避免只有系统存储里的根证书不被
        httpx 认可。
        """
        verify = _ssl_verify()
        if _is_loopback_url(url):
            with self._client(trust_env=False, verify=verify) as client:
                return client.request(method, url, **kwargs)
        try:
            with self._client(trust_env=True, verify=verify) as client:
                return client.request(method, url, **kwargs)
        except httpx.TransportError:
            with self._client(trust_env=False, verify=verify) as client:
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
        # 部门/姓名缺省时，用 AD 目录（LDAP）补全；查不到保持原值，不阻断登录。
        if self.enricher is not None and (not identity.get("department") or not identity.get("name")):
            try:
                identity = {**identity, **self.enricher.enrich(identity)}
            except Exception:  # noqa: BLE001 - 目录不可达/异常只降级，不影响登录
                pass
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
