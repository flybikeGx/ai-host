"""模拟企业 OIDC 统一登录服务（OpenID Provider），本地验证浏览器授权码 + PKCE 流程。

相对旧版「两段式 REST」，补上真实内网链路的授权页、回调与 code 交换：

- ``/.well-known/openid-configuration`` 发现文档（issuer / authorize / token / userinfo / jwks）。
- ``/.well-known/jwks.json``（HS256 对称密钥，演示用途；真实华为 IDaaS 为 RS256）。
- ``GET/POST /auth/authorize``：校验 client_id / redirect_uri（固定白名单）/ response_type /
  scope(openid) / state / nonce / code_challenge(S256)，渲染登录页，登录后 302 回跳带 ``code``。
- ``POST /auth/token``：校验一次性 code + PKCE ``code_verifier``，签发 access_token + id_token。
- ``GET /auth/userinfo``：凭 access_token 回查工号/部门/区域（OIDC 标准用户信息端点）。

**演示目录为假数据，不承载真实凭据。**

运行：``python -m agent_base oss-mock --port 8890``。
"""
from __future__ import annotations

import secrets
import time
import urllib.parse
from dataclasses import dataclass, field

from fastapi import FastAPI, Form, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..oidc import jwk_oct, pkce_challenge, sign_hs256

# 演示目录：工号 -> 密码/部门/区域（仅验证用，非真实账号）。
DIRECTORY = {
    "w000001": {"password": "demo-pass-1", "department": "平台部", "name": "王伟", "region": "y"},
    "w000002": {"password": "demo-pass-2", "department": "研发部", "name": "李娜", "region": "g"},
    "w000003": {"password": "demo-pass-3", "department": "安全部", "name": "赵强", "region": "b"},
}

DEFAULT_CLIENT_ID = "agent-base"
DEFAULT_CLIENT_SECRET = "oss-mock-demo-secret"
DEFAULT_REDIRECT_URIS = [
    "http://127.0.0.1:8765/api/auth/oss/browser/callback",
    "http://localhost:8765/api/auth/oss/browser/callback",
]

_CODE_TTL = 300
_TOKEN_TTL = 3600
_KID = "oss-mock"


@dataclass
class OidcState:
    """每次 ``create_app`` 独立的授权状态，避免测试间全局串扰。"""
    client_id: str
    client_secret: str
    redirect_uris: list[str]
    directory: dict
    auth_requests: dict = field(default_factory=dict)  # login_id -> 待登录授权请求
    codes: dict = field(default_factory=dict)          # code -> 一次性授权码
    tokens: dict = field(default_factory=dict)         # access_token -> {w3account, expires_at}


def _authorize_error(redirect_uri: str, error: str, description: str, state: str = "") -> RedirectResponse:
    params = {"error": error, "error_description": description}
    if state:
        params["state"] = state
    return RedirectResponse(f"{redirect_uri}?{urllib.parse.urlencode(params)}", status_code=302)


def _login_page(login_id: str) -> str:
    return f"""<!doctype html>
<html lang="zh"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>OSS 统一登录（模拟）</title>
<style>
body{{font-family:system-ui,sans-serif;display:flex;justify-content:center;align-items:center;min-height:100vh;margin:0;background:#f4f5f7}}
form{{background:#fff;padding:2rem;border-radius:10px;box-shadow:0 6px 24px rgba(0,0,0,.08);width:320px}}
h1{{font-size:18px;margin:0 0 1rem}}label{{display:block;font-size:13px;margin:0 0 .25rem;color:#444}}
input{{width:100%;box-sizing:border-box;padding:.5rem;margin-bottom:1rem;border:1px solid #ccc;border-radius:6px}}
button{{width:100%;padding:.5rem;border:0;border-radius:6px;background:#1a73e8;color:#fff;font-size:14px;cursor:pointer}}
.note{{font-size:12px;color:#888;margin-top:1rem}}
</style>
<form method="post" action="/auth/authorize">
<input type="hidden" name="login_id" value="{login_id}">
<h1>OSS 统一登录（模拟）</h1>
<label>工号</label><input name="account" autocomplete="username" required>
<label>密码</label><input name="password" type="password" autocomplete="current-password" required>
<button type="submit">登录并授权</button>
<p class="note">演示账号：w000001 / demo-pass-1（仅本地验证）</p>
</form></html>"""


def create_app(*, client_id: str = DEFAULT_CLIENT_ID, client_secret: str = DEFAULT_CLIENT_SECRET,
               redirect_uris: list[str] | None = None, directory: dict | None = None) -> FastAPI:
    app = FastAPI(title="OSS Mock OIDC 统一登录")
    oidc = OidcState(client_id, client_secret,
                     list(redirect_uris or DEFAULT_REDIRECT_URIS),
                     dict(directory or DIRECTORY))
    app.state.oss = oidc

    def issuer(request: Request) -> str:
        return str(request.base_url).rstrip("/")

    # ---- 发现与密钥 ---------------------------------------------------------
    @app.get("/.well-known/openid-configuration")
    def openid_configuration(request: Request):
        base = issuer(request)
        return {
            "issuer": base,
            "authorization_endpoint": base + "/auth/authorize",
            "token_endpoint": base + "/auth/token",
            "userinfo_endpoint": base + "/auth/userinfo",
            "jwks_uri": base + "/.well-known/jwks.json",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code"],
            "subject_types_supported": ["public"],
            "id_token_signing_alg_values_supported": ["HS256"],
            "scopes_supported": ["openid", "profile"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
        }

    @app.get("/.well-known/jwks.json")
    def jwks():
        return {"keys": [jwk_oct(oidc.client_secret, kid=_KID)]}

    # ---- 授权端点（OIDC 浏览器流程） ----------------------------------------
    @app.get("/auth/authorize")
    def authorize_get(request: Request, client_id: str = "", redirect_uri: str = "",
                      response_type: str = "", scope: str = "", state: str = "",
                      nonce: str = "", code_challenge: str = "", code_challenge_method: str = ""):
        redirect = redirect_uri if redirect_uri in oidc.redirect_uris else ""
        if client_id != oidc.client_id:
            if not redirect:
                raise HTTPException(400, "未知的 client_id")
            return _authorize_error(redirect, "unauthorized_client", "未知的 client_id", state)
        if redirect_uri not in oidc.redirect_uris:
            raise HTTPException(400, "redirect_uri 不在白名单内")
        if response_type != "code":
            return _authorize_error(redirect, "unsupported_response_type", "仅支持 code", state)
        if "openid" not in scope.split():
            return _authorize_error(redirect, "invalid_scope", "scope 必须包含 openid", state)
        if not (8 <= len(state) <= 512):
            return _authorize_error(redirect, "invalid_request", "缺少或非法的 state", state)
        if not nonce:
            return _authorize_error(redirect, "invalid_request", "缺少 nonce", state)
        if code_challenge_method != "S256":
            return _authorize_error(redirect, "invalid_request", "仅支持 PKCE S256", state)
        if not (43 <= len(code_challenge) <= 128):
            return _authorize_error(redirect, "invalid_request", "缺少或非法的 code_challenge", state)

        login_id = secrets.token_urlsafe(16)
        oidc.auth_requests[login_id] = {
            "client_id": client_id, "redirect_uri": redirect_uri, "state": state,
            "nonce": nonce, "code_challenge": code_challenge,
            "scope": scope, "created": time.time(),
        }
        response = HTMLResponse(_login_page(login_id))
        response.set_cookie("oss_login", login_id, httponly=True, samesite="lax",
                            max_age=_CODE_TTL, path="/auth/authorize")
        return response

    @app.post("/auth/authorize")
    def authorize_post(request: Request, login_id: str = Form(""), account: str = Form(""),
                       password: str = Form("")):
        pending = oidc.auth_requests.get(login_id)
        if pending is None or request.cookies.get("oss_login") != login_id or pending["created"] + _CODE_TTL < time.time():
            raise HTTPException(400, "登录会话已失效，请重新发起")
        entry = oidc.directory.get(account)
        if entry is None or entry["password"] != password:
            return HTMLResponse(_login_page(login_id).replace(
                "</form>", "<p style='color:#c62828;font-size:13px'>工号或密码错误</p></form>"),
                status_code=401)
        oidc.auth_requests.pop(login_id, None)
        code = secrets.token_urlsafe(32)
        oidc.codes[code] = {
            "client_id": pending["client_id"], "redirect_uri": pending["redirect_uri"],
            "w3account": account, "nonce": pending["nonce"], "scope": pending["scope"],
            "code_challenge": pending["code_challenge"], "created": time.time(),
        }
        params = urllib.parse.urlencode({"code": code, "state": pending["state"]})
        response = RedirectResponse(f"{pending['redirect_uri']}?{params}", status_code=302)
        response.delete_cookie("oss_login", path="/auth/authorize")
        return response

    # ---- token / 回查端点 ----------------------------------------------------
    @app.post("/auth/token")
    def token(request: Request, client_id: str = Form(...), grant_type: str = Form(...),
              code: str = Form(...), redirect_uri: str = Form(...), code_verifier: str = Form(...)):
        if grant_type != "authorization_code":
            raise HTTPException(400, "不支持的 grant_type")
        entry = oidc.codes.pop(code, None)
        if entry is None or entry["created"] + _CODE_TTL < time.time():
            raise HTTPException(400, "授权码无效或已过期")
        if entry["client_id"] != client_id or entry["redirect_uri"] != redirect_uri:
            raise HTTPException(400, "授权码与 client/redirect_uri 不匹配")
        if pkce_challenge(code_verifier) != entry["code_challenge"]:
            raise HTTPException(400, "PKCE code_verifier 校验失败")
        access = secrets.token_urlsafe(32)
        oidc.tokens[access] = {"w3account": entry["w3account"], "expires_at": time.time() + _TOKEN_TTL}
        now = int(time.time())
        id_token = sign_hs256({
            "iss": issuer(request), "sub": entry["w3account"], "aud": client_id,
            "iat": now, "exp": now + 300, "nonce": entry["nonce"],
        }, oidc.client_secret, kid=_KID)
        return {"access_token": access, "id_token": id_token,
                "token_type": "Bearer", "expires_in": 300}

    @app.get("/auth/userinfo")
    def userinfo(authorization: str | None = Header(default=None)):
        access = (authorization or "").removeprefix("Bearer ").strip()
        session = oidc.tokens.get(access)
        if session is None or session["expires_at"] < time.time():
            raise HTTPException(401, "access_token 无效或已过期")
        entry = oidc.directory[session["w3account"]]
        return {"sub": session["w3account"], "w3account": session["w3account"],
                "department": entry["department"], "name": entry["name"], "region": entry["region"]}

    @app.get("/health")
    def health():
        return {"ok": True}

    return app


def serve(host: str = "127.0.0.1", port: int = 8890, *, redirect_uris: list[str] | None = None,
          client_id: str = DEFAULT_CLIENT_ID, client_secret: str = DEFAULT_CLIENT_SECRET):
    import uvicorn

    uvicorn.run(create_app(client_id=client_id, client_secret=client_secret, redirect_uris=redirect_uris),
                host=host, port=port)


if __name__ == "__main__":
    serve()
