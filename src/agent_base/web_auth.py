"""Same-origin browser sessions for the existing governance accounts.

浏览器只持有 opaque HttpOnly cookie，服务端仅存其哈希；页面导航不暴露治理层令牌。
企业内网账号（OSS）走 OIDC 授权码 + PKCE 浏览器流程；身份由 id_token + userinfo
直接取自 OIDC 授权服务端，不再回查 CodeAgent CLI。
"""
from __future__ import annotations

import hashlib
import secrets
import time

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .browser_login import BrowserLoginManager
from .governance.store import BUILTIN_PERMISSIONS

COOKIE = "agent_base_session"
SESSION_SECONDS = 1200


class BrowserLogin(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=256)
    password: str = Field(min_length=1, max_length=4096)


def _callback_page(ok: bool, detail: str) -> str:
    title = "登录成功" if ok else "登录失败"
    message = "登录成功，正在关闭窗口…" if ok else (detail or "登录失败，请返回原页面重试")
    return f"""<!doctype html>
<html lang="zh"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
<style>body{{font-family:system-ui,sans-serif;display:flex;justify-content:center;align-items:center;min-height:100vh;margin:0;background:#f4f5f7;color:#333}}</style>
<script>
try{{window.opener&&window.opener.postMessage({{type:'agent-base-sso',ok:{'true' if ok else 'false'}}},location.origin);}}catch(e){{}}
setTimeout(function(){{window.close();}},{'800' if ok else '4000'});
</script>
<p>{message}</p></html>"""


class BrowserAuth:
    def __init__(self, governance, login_manager: BrowserLoginManager | None = None):
        self.gov = governance
        self.login_manager = login_manager
        with self.gov.store.connection() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS browser_sessions(
                hash TEXT PRIMARY KEY, user_id TEXT NOT NULL,
                created REAL NOT NULL, expires REAL NOT NULL)""")

    def required(self) -> bool:
        # Preserve the account-free local workspace. Once accounts are created,
        # anonymous requests must not retain global management access.
        with self.gov.store.connection() as conn:
            return bool(conn.execute("SELECT 1 FROM users LIMIT 1").fetchone())

    @staticmethod
    def digest(value: str) -> str:
        return hashlib.sha256(value.encode()).hexdigest()

    def identity(self, request: Request) -> dict | None:
        cookie = request.cookies.get(COOKIE)
        if not cookie:
            return None
        with self.gov.store.connection() as conn:
            row = conn.execute(
                "SELECT s.user_id,s.expires FROM browser_sessions s JOIN users u ON u.id=s.user_id"
                " WHERE s.hash=? AND u.status='active'", (self.digest(cookie),)).fetchone()
        if not row or row["expires"] <= time.time():
            return None
        return {"sub": row["user_id"], "jti": "browser:" + self.digest(cookie), "exp": row["expires"]}

    def current(self, request: Request) -> dict:
        identity = self.identity(request)
        state = {"authenticated": False, "login_required": self.required(),
                 "sso": {"identity_verification_configured": self.login_manager is not None,
                         "browser_login_available": self.login_manager is not None}}
        if identity:
            user = self.gov.principal(identity["sub"])
            permissions = self.gov.effective_permissions(identity["sub"], None)
            user["effective_permissions"] = permissions
            state.update(authenticated=True, user=user, expires_at=identity["exp"],
                         can_manage_workspace=set(BUILTIN_PERMISSIONS).issubset(permissions))
        return state

    def revoke(self, request: Request):
        cookie = request.cookies.get(COOKIE)
        if cookie:
            with self.gov.store.connection() as conn:
                conn.execute("DELETE FROM browser_sessions WHERE hash=?", (self.digest(cookie),))

    def establish(self, request: Request, user_id: str) -> JSONResponse:
        """Rotate the session cookie onto ``user_id`` and return a no-store response."""
        self.revoke(request)
        secret = secrets.token_urlsafe(32)
        now = time.time()
        with self.gov.store.connection() as conn:
            conn.execute("DELETE FROM browser_sessions WHERE expires<=?", (now,))
            conn.execute("INSERT INTO browser_sessions VALUES(?,?,?,?)",
                         (self.digest(secret), user_id, now, now + SESSION_SECONDS))
        result = JSONResponse({"authenticated": True}, headers={"Cache-Control": "no-store"})
        result.set_cookie(COOKIE, secret, max_age=SESSION_SECONDS, httponly=True,
                          secure=request.url.scheme == "https", samesite="lax", path="/")
        return result

    def require_workspace(self, request: Request):
        identity = self.identity(request)
        if not identity:
            raise HTTPException(401, "登录已过期，请重新登录")
        permissions = self.gov.effective_permissions(identity["sub"], None)
        # The legacy workspace exposes global management operations. Until its
        # objects are domain-scoped, only a full global administrator may enter.
        if not set(BUILTIN_PERMISSIONS).issubset(permissions):
            raise HTTPException(403, "当前账号没有全局工作台管理权限")


def register(app, config=None):
    manager = None
    if config is not None:
        oss = getattr(config, "oss", None) or {}
        if oss.get("endpoint") and oss.get("redirect_uri"):
            manager = BrowserLoginManager(
                oss["endpoint"], client_id=oss.get("client_id", "agent-base"),
                redirect_uri=oss["redirect_uri"], client_secret=oss.get("client_secret"))
    browser = BrowserAuth(app.state.governance, manager)
    app.state.browser_auth = browser

    def response(value):
        return JSONResponse(value, headers={"Cache-Control": "no-store"})

    @app.get("/api/auth/session")
    def session(request: Request):
        result = response(browser.current(request))
        if request.cookies.get(COOKIE) and not browser.identity(request):
            result.delete_cookie(COOKIE, path="/")
        return result

    @app.post("/api/auth/login")
    def login(body: BrowserLogin, request: Request):
        try:
            account = browser.gov.login(body.username.strip(), body.password)["user"]
        except ValueError as error:
            raise HTTPException(401, str(error))
        return browser.establish(request, account["id"])

    @app.post("/api/auth/oss/browser/start")
    def browser_start():
        if browser.login_manager is None:
            raise HTTPException(401, "未配置 OSS 浏览器登录")
        return response(browser.login_manager.start())

    @app.get("/api/auth/oss/browser/callback")
    def browser_callback(code: str = "", state: str = "", error: str = "", error_description: str = ""):
        if browser.login_manager is None:
            return HTMLResponse(_callback_page(False, "未配置 OSS 浏览器登录"))
        if error:
            browser.login_manager.fail(state, error_description or error)
            return HTMLResponse(_callback_page(False, error_description or error))
        try:
            identity = browser.login_manager.resolve(code, state)
        except ValueError as exc:
            return HTMLResponse(_callback_page(False, str(exc)))
        try:
            account = browser.gov.login_with_identity(identity)["user"]
        except ValueError as exc:
            browser.login_manager.fail(state, str(exc))
            return HTMLResponse(_callback_page(False, str(exc)))
        if account.get("huawei_w3account") != identity["sub"]:
            browser.login_manager.fail(state, "OIDC 身份与 id_token 工号不一致")
            return HTMLResponse(_callback_page(False, "身份与 id_token 不一致"))
        browser.login_manager.succeed(state, account["id"])
        return HTMLResponse(_callback_page(True, ""))

    @app.get("/api/auth/oss/browser/status")
    def browser_status(state: str, request: Request):
        if browser.login_manager is None:
            raise HTTPException(401, "未配置 OSS 浏览器登录")
        result = browser.login_manager.status(state)
        if result["status"] == "authenticated":
            return browser.establish(request, result["user_id"])
        if result["status"] == "error":
            raise HTTPException(401, result.get("detail") or "登录失败")
        return response({"status": "pending"})

    @app.post("/api/auth/logout")
    def logout(request: Request):
        browser.revoke(request)
        result = response({"authenticated": False})
        result.delete_cookie(COOKIE, path="/")
        return result
