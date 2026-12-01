"""Platform web wiring for first-party and third-party MCP packages.

The package manifest is the single source of page routes, navigation entries and
frontend mount contracts:

* ``spa-module`` packages (trusted first-party) serve the host SPA at their
  declared ``frontend.route`` and are gated server-side (404 when disabled);
* ``static-iframe`` packages (third-party / isolated) render a minimal host
  wrapper page at ``frontend.route`` that embeds ``/_mcp-ui/<id>/index.html``
  inside ``sandbox="allow-scripts allow-forms"`` (no ``allow-same-origin``),
  delivers a short-lived opaque capability token via ``postMessage``, and
  exposes capability-authenticated ``/api/mcp/ui/<id>/*`` endpoints;
* First-party packages with a ``backend/web.py`` module (other than ``knowledge``
  and ``file-hub``, which have explicit ordering in ``web.py``) are registered
  automatically here without adding hardcoded imports to ``web.py``.
"""
from __future__ import annotations

import hashlib
import html
import importlib
import json
import logging
import mimetypes
import secrets
import time
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .mcp_packages import (McpPackage, PackageError, PackageRegistry, default_registry,
                            package_allows)
from .mcp_runtime import PackageRuntime, SPECIALIZED_ADAPTERS

CAPABILITY_TTL = 900
ALLOWED_ASSET_SUFFIXES = {
    ".html", ".js", ".mjs", ".css", ".json", ".svg", ".png", ".jpg", ".jpeg",
    ".gif", ".webp", ".ico", ".woff", ".woff2", ".txt",
}
STATIC_IFRAME_CSP = (
    "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; connect-src 'self'; frame-ancestors 'self'; "
    "sandbox allow-scripts allow-forms"
)


class CapabilityToolCall(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tool: str = Field(min_length=1, max_length=128)
    arguments: dict = Field(default_factory=dict)


class CapabilityStore:
    """In-memory opaque capability tokens for sandboxed ``static-iframe`` UIs."""

    def __init__(self):
        self._tokens: dict[str, dict] = {}

    @staticmethod
    def _digest(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def issue(self, *, package_id: str, actor: str, scopes: list[str],
              ttl: float = CAPABILITY_TTL) -> str:
        now = time.time()
        self._prune(now)
        token = secrets.token_urlsafe(32)
        self._tokens[self._digest(token)] = {
            "package_id": package_id,
            "actor": actor,
            "scopes": list(scopes),
            "expires_at": now + ttl,
        }
        return token

    def verify(self, token: str, *, package_id: str) -> dict:
        if not token:
            raise HTTPException(401, "缺少能力票据")
        now = time.time()
        record = self._tokens.get(self._digest(token))
        if not record or record["expires_at"] <= now:
            self._tokens.pop(self._digest(token), None)
            raise HTTPException(401, "能力票据无效或已过期")
        if record["package_id"] != package_id:
            raise HTTPException(403, "能力票据不属于该 MCP 包")
        return record

    def revoke_package(self, package_id: str) -> None:
        stale = [key for key, value in self._tokens.items() if value["package_id"] == package_id]
        for key in stale:
            self._tokens.pop(key, None)

    def _prune(self, now: float) -> None:
        expired = [key for key, value in self._tokens.items() if value["expires_at"] <= now]
        for key in expired:
            self._tokens.pop(key, None)


def _page_identity(app: FastAPI, request: Request):
    """Resolve the real Identity (including status/disabled checks) for a package page."""
    resolver = getattr(app.state, "identity_resolver", None)
    if resolver is None:
        raise HTTPException(503, "身份服务未初始化")
    return resolver.resolve_page(request)


def _static_host_html(package: McpPackage, capability: str) -> str:
    title = html.escape(package.title)
    pkg_id = json.dumps(package.id)
    route = json.dumps(package.route or "")
    cap_json = json.dumps(capability)
    iframe_src = html.escape(f"/_mcp-ui/{package.id}/index.html")
    return f"""<!doctype html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title} — Agent Base</title>
<style>
  html,body{{margin:0;height:100%;background:#f5f7fa;font:14px system-ui;color:#1d2b40;display:flex;flex-direction:column}}
  header{{display:flex;align-items:center;gap:12px;padding:10px 16px;background:#fff;border-bottom:1px solid #e1e8f2}}
  header a{{color:#4f6d9f;text-decoration:none;font-size:13px}}
  header strong{{font-size:15px}}
  header small{{margin-left:auto;color:#7d90ac;font-size:12px}}
  iframe{{flex:1;width:100%;border:0;background:#fff}}
</style>
</head>
<body>
<header>
  <a href="/dashboard">← 返回工作区</a>
  <strong>{title}</strong>
  <small>沙箱隔离视图（static-iframe · capability-token）</small>
</header>
<iframe id="mcp-frame" title="{title}" src="{iframe_src}" sandbox="allow-scripts allow-forms"></iframe>
<script>
(function(){{
  const frame = document.getElementById('mcp-frame');
  const payload = {{type: 'mcp-ui/init', packageId: {pkg_id}, route: {route}, capability: {cap_json}}};
  function sendInit(){{
    if (frame && frame.contentWindow) {{
      frame.contentWindow.postMessage(payload, '*');
    }}
  }}
  frame.addEventListener('load', sendInit);
  window.addEventListener('message', function(event){{
    if (event.source !== frame.contentWindow) return;
    if (event.data && event.data.type === 'mcp-ui/hello') sendInit();
  }});
}})();
</script>
</body>
</html>"""


def _enabled_static_package(config, package_id: str) -> McpPackage:
    registry = default_registry(config.data)
    package = registry.packages.get(package_id)
    if (package is None or not package.frontend
            or package.frontend["mount"] != "static-iframe"
            or not registry.installation(package).enabled):
        raise HTTPException(404, "页面不存在")
    return package


def register(app: FastAPI, config, *, static: Path) -> PackageRegistry:
    registry = default_registry(config.data)
    app.state.mcp_packages = registry
    capabilities = CapabilityStore()
    app.state.mcp_capabilities = capabilities

    @app.get("/api/mcp/packages")
    def packages():
        """Navigation and entry points for enabled packages only."""
        current = default_registry(config.data)
        return {
            "navigation": current.navigation(),
            "static_navigation": current.static_navigation(),
            "frontends": current.frontend_modules(),
            "static_mounts": current.static_mounts(),
            "packages": current.statuses(),
        }

    for package in registry.packages.values():
        frontend = package.frontend
        if frontend and frontend["mount"] == "spa-module":
            _register_spa_page(app, config, package, static)
        if package.id not in SPECIALIZED_ADAPTERS:
            _register_package_web_api(app, config, package)

    @app.get("/apps/{package_id}", response_class=HTMLResponse)
    def static_iframe_host(package_id: str, request: Request):
        package = _enabled_static_package(config, package_id)
        if package.route != f"/apps/{package_id}":
            raise HTTPException(404, "页面不存在")
        identity = _page_identity(app, request)
        if not package_allows(identity, package):
            raise HTTPException(403, "当前账号没有该 MCP 页面权限")
        actor = identity.user_id or "local-admin"
        capability = capabilities.issue(
            package_id=package.id,
            actor=actor,
            scopes=list(package.manifest["permissions"].get("api", [])),
        )
        return HTMLResponse(
            _static_host_html(package, capability),
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": (
                    "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                    "style-src 'self' 'unsafe-inline'; frame-src 'self'; "
                    "frame-ancestors 'self'; base-uri 'none'; object-src 'none'"
                ),
            },
        )

    @app.get("/_mcp-ui/{package_id}/{asset_path:path}")
    def static_iframe_asset(package_id: str, asset_path: str):
        package = _enabled_static_package(config, package_id)
        assets_root = (package.root / package.frontend["assets"]).resolve()
        if not assets_root.is_dir():
            raise HTTPException(404, "静态资源不存在")
        rel = asset_path.lstrip("/") or "index.html"
        if ".." in Path(rel).parts or rel.endswith(".map"):
            raise HTTPException(404, "资源不可访问")
        target = (assets_root / rel).resolve()
        try:
            target.relative_to(assets_root)
        except ValueError:
            raise HTTPException(404, "资源不可访问") from None
        if not target.is_file() or target.suffix.lower() not in ALLOWED_ASSET_SUFFIXES:
            raise HTTPException(404, "资源不存在")
        media_type, _ = mimetypes.guess_type(str(target))
        return FileResponse(
            target,
            media_type=media_type or "application/octet-stream",
            headers={
                "Content-Security-Policy": STATIC_IFRAME_CSP,
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
            },
        )

    @app.get("/api/mcp/ui/{package_id}/status")
    def static_iframe_status(package_id: str, request: Request):
        package = _enabled_static_package(config, package_id)
        cap = capabilities.verify(request.headers.get("x-mcp-capability", ""), package_id=package.id)
        service = PackageRuntime(config, package).status()
        service.pop("endpoint", None)
        return JSONResponse(
            {"package": {"id": package.id, "title": package.title, "version": package.version},
             "actor": cap["actor"], "scopes": cap["scopes"], "service": service},
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/mcp/ui/{package_id}/tool")
    async def static_iframe_tool(package_id: str, body: CapabilityToolCall, request: Request):
        package = _enabled_static_package(config, package_id)
        cap = capabilities.verify(request.headers.get("x-mcp-capability", ""), package_id=package.id)
        actor = cap.get("actor")
        if actor and actor != "local-admin":
            try:
                user = app.state.governance.store.get_user(actor)
            except ValueError:
                raise HTTPException(401, "能力票据对应账号已失效") from None
            if user.get("status") != "active":
                raise HTTPException(401, "账号不可用")
            required = set(package.frontend.get("requires", []))
            if required:
                granted = set(app.state.governance.effective_permissions(actor, None))
                if not required.issubset(granted):
                    raise HTTPException(403, "账号已失去该 MCP 包权限")
        allowed_tools = set(package.manifest["permissions"].get("service_tools", []))
        if body.tool not in allowed_tools:
            raise HTTPException(403, f"工具不在包声明范围内：{body.tool}")
        runtime = PackageRuntime(config, package)
        status = runtime.ensure()
        token = runtime.control_token()
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        async with httpx.AsyncClient(headers={"Authorization": "Bearer " + token},
                                     trust_env=False, timeout=15.0) as client:
            async with streamable_http_client(status["endpoint"], http_client=client) as streams:
                async with ClientSession(streams[0], streams[1]) as session:
                    await session.initialize()
                    result = await session.call_tool(body.tool, body.arguments)
        text = result.content[0].text if result.content else ""
        try:
            data = json.loads(text)
        except ValueError:
            data = text
        return JSONResponse({"is_error": bool(result.isError), "result": data},
                            headers={"Cache-Control": "no-store"})

    return registry


def _register_spa_page(app: FastAPI, config, package: McpPackage, static: Path) -> None:
    route = package.frontend["route"]

    @app.get(route, response_class=HTMLResponse)
    def page(request: Request):
        # Enforced on the server so hiding the sidebar is never the boundary.
        current = default_registry(config.data)
        found = current.packages.get(package.id)
        if found is None or not current.installation(found).enabled:
            raise HTTPException(404, "页面不存在")
        try:
            identity = _page_identity(app, request)
        except HTTPException:
            identity = None  # let the SPA render the login page
        if identity is not None and not package_allows(identity, package):
            raise HTTPException(404, "页面不存在")
        if not (static / "index.html").is_file():
            raise HTTPException(503, "请先在 frontend 目录执行 npm ci && npm run build")
        return FileResponse(static / "index.html", headers={"Cache-Control": "no-cache"})


def _register_package_web_api(app: FastAPI, config, package: McpPackage) -> None:
    module_name = f"first_party.{package.id.replace('-', '_')}.backend.web"
    try:
        module = importlib.import_module(module_name)
    except ModuleNotFoundError as error:
        if error.name == module_name or error.name.startswith(f"first_party.{package.id.replace('-', '_')}"):
            return
        raise
    except PackageError:
        logging.exception("Failed to load web API for package %s", package.id)
        return
    hook = getattr(module, "register", None)
    if hook is not None:
        hook(app, config)
