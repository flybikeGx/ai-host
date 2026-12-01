"""SSO 浏览器登录路由；与本地密码登录分离，便于内外网替换本目录。"""
from __future__ import annotations

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from .browser_login import BrowserLoginManager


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


def register(app, browser, config) -> None:
    """注册 SSO 路由；``browser`` 是共享的 BrowserAuth 会话管理器。"""
    manager = None
    if config is not None:
        oss = getattr(config, "oss", None) or {}
        if oss.get("endpoint") and oss.get("redirect_uri"):
            manager = BrowserLoginManager(
                oss["endpoint"], client_id=oss.get("client_id", "agent-base"),
                redirect_uri=oss["redirect_uri"], client_secret=oss.get("client_secret"))
    browser.login_manager = manager

    def response(value):
        return JSONResponse(value, headers={"Cache-Control": "no-store"})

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
