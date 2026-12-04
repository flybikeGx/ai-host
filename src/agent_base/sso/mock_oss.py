"""模拟内网 OSS 代理 + CodeAgent CLI 统一登录服务（外网开发用）。

相对旧版「OIDC Provider」，改成 OSS 代理 + client_code 轮询链路，外网开发时把
``[oss]`` 的 ``authorize_url``/``endpoint`` 指向本服务即可跑通完整流程：

- ``GET/POST /ssoproxysvr/oauth2/authorize``：SSO 授权页（登录表单），登录成功后
  按 ``redirect_uri`` 回跳 CodeAgent CLI 回调并登记 ``client_code → token``。
- ``GET /codeAgentPro/oauth/callback``：CodeAgent CLI 回调页（登录成功提示）。
- ``POST /codeAgentPro/oauth/getToken``：平台用 JSON ``clientCode`` + ``redirectUrl``
  （与授权链接里的回跳地址完全一致）轮询换 token；未授权时返回 HTTP 200 +
  ``access_token: null``。
- ``POST /codeAgentPro/auth/internal/getUserDetail``：凭 ``X-Auth-Token`` 回查
  工号/部门/姓名（返回真实契约 ``department`` + ``name``，不是 ``departmentPath``）。

**演示目录为假数据，不承载真实凭据。**

运行：``python -m agent_base oss-mock --port 8890``。
"""
from __future__ import annotations

import secrets
import time
import urllib.parse
from dataclasses import dataclass, field

from fastapi import Body, FastAPI, Form, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

# 演示目录：工号 -> 密码/部门/姓名/区域（仅验证用，非真实账号）。
DIRECTORY = {
    "w000001": {"password": "demo-pass-1", "department": "平台部", "name": "王伟", "region": "y"},
    "w000002": {"password": "demo-pass-2", "department": "研发部", "name": "李娜", "region": "g"},
    "w000003": {"password": "demo-pass-3", "department": "安全部", "name": "赵强", "region": "b"},
}

DEFAULT_CLIENT_ID = "com.huawei.devmind.codebot.apibot"

_LOGIN_TTL = 300
_TOKEN_TTL = 3600


@dataclass
class OssState:
    """每次 ``create_app`` 独立的授权状态，避免测试间全局串扰。"""
    client_id: str
    directory: dict
    auth_requests: dict = field(default_factory=dict)      # login_id -> 待登录授权请求
    tokens: dict = field(default_factory=dict)             # token -> {w3account, expires_at}
    tokens_by_client_code: dict = field(default_factory=dict)  # client_code -> token
    redirects_by_client_code: dict = field(default_factory=dict)  # client_code -> redirect_uri


def _callback_url(request: Request) -> str:
    return str(request.base_url).rstrip("/") + "/codeAgentPro/oauth/callback"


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
<form method="post" action="/ssoproxysvr/oauth2/authorize">
<input type="hidden" name="login_id" value="{login_id}">
<h1>OSS 统一登录（模拟）</h1>
<label>工号</label><input name="account" autocomplete="username" required>
<label>密码</label><input name="password" type="password" autocomplete="current-password" required>
<button type="submit">登录并授权</button>
<p class="note">演示账号：w000001 / demo-pass-1（仅本地验证）</p>
</form></html>"""


def _success_page() -> str:
    return """<!doctype html>
<html lang="zh"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>登录成功</title>
<style>body{{font-family:system-ui,sans-serif;display:flex;justify-content:center;align-items:center;min-height:100vh;margin:0;background:#f4f5f7;color:#333}}</style>
<script>try{{window.opener&&window.opener.postMessage({{type:'agent-base-sso',ok:true}},'*');}}catch(e){{}}setTimeout(function(){{window.close();}},800);</script>
<p>登录成功，正在关闭窗口…</p></html>"""


def create_app(*, client_id: str = DEFAULT_CLIENT_ID, directory: dict | None = None) -> FastAPI:
    app = FastAPI(title="OSS Mock 统一登录（代理 + client_code）")
    oss = OssState(client_id, dict(directory or DIRECTORY))
    app.state.oss = oss

    # ---- SSO 授权页 ----------------------------------------------------------
    @app.get("/ssoproxysvr/oauth2/authorize")
    def authorize_get(request: Request, client_id: str = "", redirect_uri: str = "",
                      scope: str = "", response_type: str = "", scope_resource: str = ""):
        if client_id != oss.client_id:
            raise HTTPException(400, "未知的 client_id")
        if not redirect_uri.startswith(_callback_url(request) + "?"):
            raise HTTPException(400, "redirect_uri 不在白名单内")
        if response_type != "code":
            raise HTTPException(400, "仅支持 code")
        query = urllib.parse.parse_qs(urllib.parse.urlparse(redirect_uri).query)
        if not query.get("client_code"):
            raise HTTPException(400, "redirect_uri 缺少 client_code")
        login_id = secrets.token_urlsafe(16)
        oss.auth_requests[login_id] = {"redirect_uri": redirect_uri, "created": time.time()}
        response = HTMLResponse(_login_page(login_id))
        response.set_cookie("oss_login", login_id, httponly=True, samesite="lax",
                            max_age=_LOGIN_TTL, path="/ssoproxysvr/oauth2/authorize")
        return response

    @app.post("/ssoproxysvr/oauth2/authorize")
    def authorize_post(request: Request, login_id: str = Form(""), account: str = Form(""),
                       password: str = Form("")):
        pending = oss.auth_requests.get(login_id)
        if (pending is None or request.cookies.get("oss_login") != login_id
                or pending["created"] + _LOGIN_TTL < time.time()):
            raise HTTPException(400, "登录会话已失效，请重新发起")
        entry = oss.directory.get(account)
        if entry is None or entry["password"] != password:
            return HTMLResponse(_login_page(login_id).replace(
                "</form>", "<p style='color:#c62828;font-size:13px'>工号或密码错误</p></form>"),
                status_code=401)
        oss.auth_requests.pop(login_id, None)
        redirect_uri = pending["redirect_uri"]
        client_code = urllib.parse.parse_qs(urllib.parse.urlparse(redirect_uri).query)["client_code"][0]
        token = secrets.token_urlsafe(32)
        oss.tokens[token] = {"w3account": account, "expires_at": time.time() + _TOKEN_TTL}
        oss.tokens_by_client_code[client_code] = token
        oss.redirects_by_client_code[client_code] = redirect_uri
        response = RedirectResponse(redirect_uri, status_code=302)
        response.delete_cookie("oss_login", path="/ssoproxysvr/oauth2/authorize")
        return response

    # ---- CodeAgent CLI 代理 --------------------------------------------------
    @app.get("/codeAgentPro/oauth/callback")
    def callback(client_code: str = ""):
        if client_code not in oss.tokens_by_client_code:
            raise HTTPException(400, "未知的 client_code")
        return HTMLResponse(_success_page())

    @app.post("/codeAgentPro/oauth/getToken")
    def get_token(payload: dict = Body(...)):
        client_code = payload.get("clientCode") or ""
        redirect_url = payload.get("redirectUrl") or ""
        token = oss.tokens_by_client_code.get(client_code)
        if token is not None and redirect_url != oss.redirects_by_client_code.get(client_code):
            raise HTTPException(400, "redirectUrl 与授权时的回跳地址不一致")
        # 真实契约：未授权也是 HTTP 200，只是 access_token 为 null。
        return {"access_token": token, "token_type": "Bearer"}

    @app.post("/codeAgentPro/auth/internal/getUserDetail")
    def get_user_detail(x_auth_token: str | None = Header(default=None)):
        if not x_auth_token:
            raise HTTPException(401, "缺少 X-Auth-Token")
        session = oss.tokens.get(x_auth_token)
        if session is None or session["expires_at"] < time.time():
            raise HTTPException(401, "token 无效或已过期")
        entry = oss.directory[session["w3account"]]
        return {"data": {"w3account": session["w3account"],
                         "department": entry["department"],
                         "name": entry["name"],
                         "region": entry["region"]}}

    @app.get("/health")
    def health():
        return {"ok": True}

    return app


def serve(host: str = "127.0.0.1", port: int = 8890, *,
          client_id: str = DEFAULT_CLIENT_ID):
    import uvicorn

    uvicorn.run(create_app(client_id=client_id), host=host, port=port)


if __name__ == "__main__":
    serve()
