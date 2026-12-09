"""``[oss]`` 配置解析：OSS 代理 + client_code 轮询。

内网链路不再走平台自己的 OIDC 回调页，而是：

- 平台生成 ``client_code``，浏览器跳到 SSO 授权页（``authorize_url``）；
- SSO 授权后回跳到 CodeAgent CLI 内网固定地址（``{endpoint}/oauth/callback?client_code=…``）；
- 平台用 ``client_code`` 轮询 ``{endpoint}/oauth/getToken`` 拿 token；
- 再用 token 调 ``{endpoint}/auth/internal/getUserDetail`` 取工号/部门/姓名。

所以 ``[oss]`` 只要求 CodeAgent CLI 代理基址（``endpoint``）：回跳/取 token/查身份
的路径固定，由代理基址派生；SSO 授权页（``authorize_url``）有内网默认值，只有
反代/本地 mock 等场景才需要显式覆盖。
"""
from __future__ import annotations

import os
from urllib.parse import urlparse, urlunparse

# 真实内网 CodeAgent 应用注册的 client_id；本地 mock 也使用同一值，保证
# 「只配 endpoint」即可直接对接内网 SSO。
DEFAULT_CLIENT_ID = "com.huawei.devmind.codebot.apibot"
DEFAULT_SCOPE = "1000"
DEFAULT_SCOPE_RESOURCE = "devuc"

# 内网 SSO 授权页；endpoint 只描述 CodeAgent CLI 代理，授权页主机固定，可用
# [oss].authorize_url 或 AGENT_BASE_OSS_AUTHORIZE_URL 覆盖。
DEFAULT_AUTHORIZE_URL = (
    "https://ssoproxysvr.cd-cloud-ssoproxysvr.szv.dragon.tools.huawei.com"
    "/ssoproxysvr/oauth2/authorize")

CODEAGENT_PRO_SEGMENT = "/codeAgentPro"

CALLBACK_PATH = "/oauth/callback"
GET_TOKEN_PATH = "/oauth/getToken"
GET_USER_DETAIL_PATH = "/auth/internal/getUserDetail"


def normalize_endpoint(endpoint: str) -> str:
    """把 CodeAgent CLI 代理基址归一到 ``…/codeAgentPro``。

    允许只配主机根地址（自动补 ``/codeAgentPro``），也兼容已经带该段、或历史
    拼写 ``codAgentPro`` 的配置，避免派生 callback/getToken 路径时缺段或重复。
    """
    base = endpoint.rstrip("/")
    parsed = urlparse(base)
    path = parsed.path.rstrip("/")
    directory, _, last = path.rpartition("/")
    if last.lower() in {"codeagentpro", "codagentpro"}:
        path = directory
    return urlunparse(parsed._replace(path=f"{path}{CODEAGENT_PRO_SEGMENT}"))


def _http_endpoint(value: str, label: str) -> str:
    if not isinstance(value, str) or not value.startswith(("http://", "https://")):
        raise ValueError(f"{label} 必须是 HTTP(S) 端点")
    parsed = urlparse(value)
    if parsed.username or parsed.password or parsed.query or parsed.fragment or not parsed.netloc:
        raise ValueError(f"{label} 不得包含凭据、查询或片段")
    return value.rstrip("/")


def parse_oss(raw) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("oss 必须是表")
    unknown = set(raw) - {"endpoint", "authorize_url", "client_id", "scope", "scope_resource"}
    if unknown:
        raise ValueError(f"oss 包含不支持的字段：{sorted(unknown)}")
    endpoint = os.environ.get("AGENT_BASE_OSS_ENDPOINT") or raw.get("endpoint")
    authorize_url = os.environ.get("AGENT_BASE_OSS_AUTHORIZE_URL") or raw.get("authorize_url")
    if endpoint is None:
        # 只有 endpoint 是启用 OSS 的开关；单独配 authorize_url 没有意义。
        if authorize_url is not None:
            raise ValueError("oss.endpoint 必须配置（CodeAgent CLI 代理基址）")
        return {}
    authorize_url = authorize_url or DEFAULT_AUTHORIZE_URL
    result = {
        "endpoint": _http_endpoint(endpoint, "oss.endpoint"),
        "authorize_url": _http_endpoint(authorize_url, "oss.authorize_url"),
    }
    client_id = raw.get("client_id", DEFAULT_CLIENT_ID)
    if not isinstance(client_id, str) or not client_id or any(ch.isspace() for ch in client_id):
        raise ValueError("oss.client_id 必须是非空且不含空白的字符串")
    result["client_id"] = client_id
    scope = raw.get("scope", DEFAULT_SCOPE)
    if not isinstance(scope, str) or not scope.strip():
        raise ValueError("oss.scope 必须是非空字符串")
    result["scope"] = scope.strip()
    scope_resource = raw.get("scope_resource", DEFAULT_SCOPE_RESOURCE)
    if not isinstance(scope_resource, str) or not scope_resource.strip():
        raise ValueError("oss.scope_resource 必须是非空字符串")
    result["scope_resource"] = scope_resource.strip()
    return result


LDAP_BACKENDS = ("auto", "ado", "ldap", "mock")


def parse_ldap(raw) -> dict:
    """``[ldap]`` 配置解析：OSS 登录后查 AD 目录补部门/姓名。

    匿名、明文（389）是内网现状；``host``（启用开关）与 ``base_dn`` 是真实后端
    的必要项。``backend`` 显式指定后端：``auto``（默认，按环境自动选）/
    ``ado`` / ``ldap`` / ``mock``。
    """
    if not isinstance(raw, dict):
        raise ValueError("ldap 必须是表")
    unknown = set(raw) - {"host", "base_dn", "port", "use_ssl", "backend"}
    if unknown:
        raise ValueError(f"ldap 包含不支持的字段：{sorted(unknown)}")
    backend = raw.get("backend", "auto")
    if not isinstance(backend, str) or backend not in LDAP_BACKENDS:
        raise ValueError(f"ldap.backend 必须是 {'/'.join(LDAP_BACKENDS)} 之一")
    host = raw.get("host")
    if host is None:
        # 显式 mock 无需 host；ado/ldap 必须有 host；auto 无 host 视为未启用。
        if backend in {"ado", "ldap"}:
            raise ValueError("ldap.backend=ado/ldap 时必须配置 ldap.host")
        return {"backend": backend} if backend == "mock" else {}
    if not isinstance(host, str) or not host or any(ch.isspace() for ch in host):
        raise ValueError("ldap.host 必须是非空且不含空白的主机名")
    base_dn = raw.get("base_dn")
    if not isinstance(base_dn, str) or not base_dn.strip():
        raise ValueError("ldap.base_dn 必须配置（如 DC=china,DC=huawei,DC=com）")
    port = raw.get("port", 389)
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        raise ValueError("ldap.port 必须是 1–65535 的整数")
    use_ssl = raw.get("use_ssl", False)
    if not isinstance(use_ssl, bool):
        raise ValueError("ldap.use_ssl 必须是布尔值")
    return {"backend": backend, "host": host, "base_dn": base_dn.strip(),
            "port": port, "use_ssl": use_ssl}
