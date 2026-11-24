"""Platform web wiring for first-party MCP packages.

AIHO-33 D2 pilot. The package manifest is the only source of a page route and
a navigation entry: this module turns enabled ``spa-module`` packages into
served pages and exposes ``/api/mcp/packages`` so the SPA can build its sidebar
from the same data. Disabling a package hides the entry and makes the route
404 without touching the package's business API or data.
"""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse

from .mcp_packages import PackageRegistry, default_registry


def register(app: FastAPI, config, *, static: Path) -> PackageRegistry:
    registry = default_registry(config.data)
    app.state.mcp_packages = registry

    @app.get("/api/mcp/packages")
    def packages():
        """Navigation and entry points for enabled packages only."""
        return {
            "navigation": registry.navigation(),
            "frontends": registry.frontend_modules(),
            "static_mounts": registry.static_mounts(),
            "packages": registry.statuses(),
        }

    for package in registry.packages.values():
        frontend = package.frontend
        if not frontend:
            continue
        if frontend["mount"] == "spa-module":
            _register_spa_page(app, registry, package, static)
        else:
            _mount_static_iframe(app, package)
    return registry


def _register_spa_page(app: FastAPI, registry: PackageRegistry, package, static: Path) -> None:
    route = package.frontend["route"]

    @app.get(route, response_class=HTMLResponse)
    def page():
        # Enforced on the server so hiding the sidebar is never the boundary.
        if not registry.installation(package).enabled:
            raise HTTPException(404, "页面不存在")
        if not (static / "index.html").is_file():
            raise HTTPException(503, "请先在 frontend 目录执行 npm ci && npm run build")
        return FileResponse(static / "index.html", headers={"Cache-Control": "no-cache"})


def _mount_static_iframe(app: FastAPI, package) -> None:
    from fastapi.staticfiles import StaticFiles

    assets = (package.root / package.frontend["assets"]).resolve()
    if not assets.is_dir():
        # Build artifacts may legitimately be absent before a package is built.
        return
    app.mount(f"/_mcp-ui/{package.id}", StaticFiles(directory=assets, html=True),
              name=f"mcp-ui-{package.id}")
