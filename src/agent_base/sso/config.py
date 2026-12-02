"""``[oss]`` 配置解析：OSS 代理 + client_code 轮询。

内网链路不再走平台自己的 OIDC 回调页，而是：

- 平台生成 ``client_code``，浏览器跳到 SSO 授权页（``authorize_url``）；
- SSO 授权后回跳到 CodeAgent CLI 内网固定地址（``{endpoint}/oauth/callback?client_code=…``）；
- 平台用 ``client_code`` 轮询 ``{endpoint}/oauth/getToken`` 拿 token；
- 再用 token 调 ``{endpoint}/auth/internal/getUserDetail`` 取工号/部门/姓名。

所以 ``[oss]`` 只需两段地址：SSO 授权页（``authorize_url``）与 CodeAgent CLI
代理基址（``endpoint``），其余回跳/取 token/查身份的路径固定，由代理基址派生。
"""
from __future__ import annotations

import os
from urllib.parse import urlparse

DEFAULT_CLIENT_ID = "agent-base"
DEFAULT_SCOPE = "1000"
DEFAULT_SCOPE_RESOURCE = "devuc"

CALLBACK_PATH = "/oauth/callback"
GET_TOKEN_PATH = "/oauth/getToken"
GET_USER_DETAIL_PATH = "/auth/internal/getUserDetail"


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
    if endpoint is None and authorize_url is None:
        return {}
    if endpoint is None:
        raise ValueError("oss.endpoint 必须配置（CodeAgent CLI 代理基址）")
    if authorize_url is None:
        raise ValueError("oss.authorize_url 必须配置（SSO 授权页）")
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
