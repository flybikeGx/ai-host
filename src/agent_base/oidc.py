"""OIDC / PKCE / JWT 原语（仅标准库）。

模拟 OSS 服务（``mocks/oss.py``，充当 OpenID Provider）与浏览器登录客户端
（``browser_login.py``，充当 Relying Party）共用：PKCE(S256) challenge、HS256
紧凑 JWT 签名与校验、对称密钥的 JWK 表示。真实华为 IDaaS 用 RS256 非对称签名，
这里用 HS256 是因为模拟端与平台端共享同一演示密钥、且仓库约定不引入新依赖；
校验入口按 JWKS 的 ``kid`` 取键，未来换 RS256 只需扩展 ``kty=RSA`` 分支。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time

__all__ = [
    "b64url",
    "b64url_decode",
    "pkce_verifier",
    "pkce_challenge",
    "sign_hs256",
    "split_jwt",
    "verify_hs256",
    "jwk_oct",
]


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def pkce_verifier() -> str:
    return b64url(secrets.token_bytes(32))


def pkce_challenge(verifier: str) -> str:
    return b64url(hashlib.sha256(verifier.encode("ascii")).digest())


def sign_hs256(claims: dict, secret: str, *, kid: str = "oss-mock") -> str:
    """签发 HS256 紧凑 JWT（``header.payload.signature``）。"""
    header = {"alg": "HS256", "typ": "JWT", "kid": kid}
    body = (b64url(json.dumps(header, separators=(",", ":")).encode("utf-8")) + "."
            + b64url(json.dumps(claims, separators=(",", ":")).encode("utf-8")))
    signature = b64url(hmac.new(secret.encode("ascii"), body.encode("ascii"), hashlib.sha256).digest())
    return f"{body}.{signature}"


def split_jwt(token: str) -> tuple[dict, dict]:
    """拆解紧凑 JWT，返回 ``(header, claims)``（不校验签名）。"""
    try:
        header_b64, payload_b64, _signature = token.split(".", 2)
    except ValueError:
        raise ValueError("token 格式无效") from None
    try:
        header = json.loads(b64url_decode(header_b64))
        claims = json.loads(b64url_decode(payload_b64))
    except (ValueError, TypeError, UnicodeError):
        raise ValueError("token 载荷无效") from None
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise ValueError("token 载荷无效")
    return header, claims


def verify_hs256(token: str, key: bytes, *, iss: str, aud: str, nonce: str | None = None,
                 now: float | None = None) -> dict:
    """校验 HS256 id_token 的签名、issuer、audience、nonce 与有效期，返回 claims。"""
    if now is None:
        now = time.time()
    try:
        header_b64, payload_b64, signature = token.split(".", 2)
    except ValueError:
        raise ValueError("id_token 格式无效") from None
    expected = b64url(hmac.new(key, f"{header_b64}.{payload_b64}".encode("ascii"), hashlib.sha256).digest())
    if not hmac.compare_digest(expected, signature):
        raise ValueError("id_token 签名无效")
    header, claims = split_jwt(token)
    if header.get("alg") != "HS256":
        raise ValueError("不支持的 id_token 签名算法")
    if claims.get("iss") != iss:
        raise ValueError("id_token issuer 不匹配")
    audience = claims.get("aud")
    accepted = audience if isinstance(audience, list) else [audience]
    if aud not in accepted:
        raise ValueError("id_token audience 不匹配")
    if nonce is not None and claims.get("nonce") != nonce:
        raise ValueError("id_token nonce 不匹配")
    expiry = claims.get("exp")
    if isinstance(expiry, bool) or not isinstance(expiry, (int, float)) or expiry <= now:
        raise ValueError("id_token 已过期或缺少有效期")
    return claims


def jwk_oct(secret: str, *, kid: str = "oss-mock") -> dict:
    """对称密钥的 JWK 表示（HS256 用 ``kty=oct``）。"""
    return {"kty": "oct", "kid": kid, "alg": "HS256", "use": "sig", "k": b64url(secret.encode("ascii"))}
