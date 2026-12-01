"""``[oss]`` 配置解析：内外网 SSO 配置差异集中在本目录。"""
from __future__ import annotations

import os
from urllib.parse import urlparse


def parse_oss(raw) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("oss 必须是表")
    unknown = set(raw) - {"endpoint", "client_id", "client_secret", "redirect_uri"}
    if unknown:
        raise ValueError(f"oss 包含不支持的字段：{sorted(unknown)}")
    endpoint = os.environ.get("AGENT_BASE_OSS_ENDPOINT") or raw.get("endpoint")
    if endpoint is None:
        return {}
    if not isinstance(endpoint, str) or not endpoint.startswith(("http://", "https://")):
        raise ValueError("oss.endpoint 必须是 HTTP(S) 端点")
    parsed = urlparse(endpoint)
    if parsed.username or parsed.password or parsed.query or parsed.fragment or not parsed.netloc:
        raise ValueError("oss.endpoint 不得包含凭据、查询或片段")
    result = {"endpoint": endpoint.rstrip("/")}
    client_id = raw.get("client_id")
    if client_id is not None:
        if not isinstance(client_id, str) or not client_id or any(ch.isspace() for ch in client_id):
            raise ValueError("oss.client_id 必须是非空且不含空白的字符串")
        result["client_id"] = client_id
    client_secret = raw.get("client_secret")
    if client_secret is not None:
        if not isinstance(client_secret, str) or not client_secret:
            raise ValueError("oss.client_secret 必须是非空字符串")
        result["client_secret"] = client_secret
    redirect_uri = raw.get("redirect_uri")
    if redirect_uri is not None:
        if not isinstance(redirect_uri, str) or not redirect_uri.startswith(("http://", "https://")):
            raise ValueError("oss.redirect_uri 必须是 HTTP(S) 端点")
        parsed_redirect = urlparse(redirect_uri)
        if (parsed_redirect.username or parsed_redirect.password or parsed_redirect.fragment
                or not parsed_redirect.netloc):
            raise ValueError("oss.redirect_uri 不得包含凭据或片段")
        result["redirect_uri"] = redirect_uri
    return result

