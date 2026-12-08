"""SSO 浏览器登录路由；与本地密码登录分离，便于内外网替换本目录。

OSS 代理 + client_code 轮询链路：平台只有 ``/start``（生成 client_code、返回授权页）
与 ``/status``（轮询 getToken/getUserDetail → 建号/映射 → 发会话）两个端点；SSO 授权
后的回跳发生在 CodeAgent CLI 内网固定地址，不再回到平台。
"""
from __future__ import annotations

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from .browser_login import OssProxyLoginManager, SqliteLoginStore


def _build_enricher(config) -> "IdentityEnricher | None":
    """按 ``[ldap]`` 配置构建 AD 目录补全器；未配置时返回 ``None``（不启用）。"""
    ldap_config = getattr(config, "ldap", None) or {}
    if not ldap_config.get("host"):
        return None
    from .ldap_directory import AdLdapDirectory, IdentityEnricher

    directory = AdLdapDirectory(
        ldap_config["host"], ldap_config.get("base_dn", ""),
        port=ldap_config.get("port", 389), use_ssl=ldap_config.get("use_ssl", False))
    return IdentityEnricher(directory)


def register(app, browser, config) -> None:
    """注册 SSO 路由；``browser`` 是共享的 BrowserAuth 会话管理器。

    ``config`` 为完整 Config：``config.oss`` 提供 OSS 配置，``config.data`` 提供
    持久化目录。pending 登录写入 SQLite，多 worker/重启后仍可按 client_code 恢复。
    """
    manager = None
    if config is not None:
        oss = getattr(config, "oss", None) or {}
        # 只配 endpoint 就启用；authorize_url 由 parse_oss 补内网默认值。
        if oss.get("endpoint"):
            manager = OssProxyLoginManager.from_oss(
                oss, store=SqliteLoginStore(config.data), enricher=_build_enricher(config))
    browser.login_manager = manager

    def response(value):
        return JSONResponse(value, headers={"Cache-Control": "no-store"})

    @app.post("/api/auth/oss/browser/start")
    def browser_start():
        if browser.login_manager is None:
            raise HTTPException(401, "未配置 OSS 浏览器登录")
        return response(browser.login_manager.start())

    @app.get("/api/auth/oss/browser/status")
    def browser_status(client_code: str, request: Request):
        if browser.login_manager is None:
            raise HTTPException(401, "未配置 OSS 浏览器登录")
        try:
            identity = browser.login_manager.exchange(client_code)
        except ValueError as exc:
            raise HTTPException(401, str(exc))
        if identity is None:
            return response({"status": "pending"})
        try:
            account = browser.gov.login_with_identity(identity)["user"]
        except ValueError as exc:
            browser.login_manager.fail(client_code, str(exc))
            raise HTTPException(401, str(exc))
        browser.login_manager.succeed(client_code, account["id"])
        return browser.establish(request, account["id"])
