"""AIHO-33 D4 verification: scaffold CLI, third-party static-iframe package, and three-package gating."""
import asyncio
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from agent_base.config import PROJECT
from agent_base.mcp_discovery import MCPDiscovery
from agent_base.mcp_packages import Installations, default_registry, load_package, scaffold_package
from agent_base.mcp_runtime import PackageRuntime, activate, install_package, issue_grant
from agent_base.web import create_app
from first_party.file_hub.backend.service import FileHubService
from first_party.info_board.backend.store import InfoBoard
from first_party.knowledge.backend.service import KnowledgeService

EXAMPLE_THIRD_PARTY = PROJECT / "examples" / "mcp-packages" / "echo_panel"


def _run_cli(config_path: Path, *args: str) -> dict:
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(PROJECT / "src"), str(PROJECT)])}
    proc = subprocess.run(
        [sys.executable, "-m", "agent_base", "--config", str(config_path), *args],
        capture_output=True, text=True, env=env, timeout=60,
    )
    assert proc.returncode == 0, f"CLI failed ({args}): {proc.stderr or proc.stdout}"
    return json.loads(proc.stdout)


def test_mcp_new_scaffold_and_lifecycle(config, tmp_path):
    target_parent = tmp_path / "custom_packages"
    created = _run_cli(
        config.path, "mcp", "new", "notice-demo",
        "--title", "公告演示", "--route", "/notice-demo",
        "--target", str(target_parent),
    )
    assert created["ok"] is True
    assert created["id"] == "notice-demo"
    assert created["route"] == "/notice-demo"
    pkg_dir = Path(created["root"])
    assert pkg_dir == target_parent / "notice_demo"

    # Validate the scaffolded package with the CLI.
    validated = _run_cli(config.path, "mcp", "validate", str(pkg_dir))
    assert validated["ok"] is True
    assert validated["packages"][0]["id"] == "notice-demo"

    # Install, verify real MCP echo tool, disable, and uninstall.
    try:
        installed = _run_cli(config.path, "mcp", "install", str(pkg_dir))
        assert installed["ok"] is True
        assert installed["package"]["installed"] is True
        assert installed["package"]["enabled"] is True
        assert installed["service"]["state"] == "healthy"

        pkg = load_package(pkg_dir)
        runtime = PackageRuntime(config, pkg)
        token = issue_grant(runtime.control_token(), actor="test:scaffold", expires=time.time() + 120)

        async def call_echo():
            from mcp import ClientSession
            from mcp.client.streamable_http import streamable_http_client
            async with httpx.AsyncClient(headers={"Authorization": "Bearer " + token}, trust_env=False) as client:
                async with streamable_http_client(installed["service"]["endpoint"], http_client=client) as streams:
                    async with ClientSession(streams[0], streams[1]) as session:
                        await session.initialize()
                        res = await session.call_tool("echo", {"text": "scaffold-ok"})
                        assert not res.isError
                        return json.loads(res.content[0].text)

        assert asyncio.run(call_echo()) == {"echo": "scaffold-ok"}

        disabled = _run_cli(config.path, "mcp", "disable", "notice-demo")
        assert disabled["package"]["enabled"] is False
        assert disabled["service"]["state"] == "disabled"

        uninstalled = _run_cli(config.path, "mcp", "uninstall", "notice-demo")
        assert uninstalled["package"]["installed"] is False
    finally:
        PackageRuntime(config, load_package(pkg_dir)).stop()


def test_third_party_static_iframe_package_end_to_end(config):
    # Validate the checked-in third-party example package.
    validated = _run_cli(config.path, "mcp", "validate", str(EXAMPLE_THIRD_PARTY))
    assert validated["ok"] is True
    assert validated["packages"][0]["id"] == "echo-panel"
    assert validated["packages"][0]["mount"] == "static-iframe"

    pkg = load_package(EXAMPLE_THIRD_PARTY)
    try:
        # Install via CLI by path — exact same contract as first-party packages.
        installed = _run_cli(config.path, "mcp", "install", str(EXAMPLE_THIRD_PARTY))
        assert installed["ok"] is True
        assert installed["service"]["state"] == "healthy"
        assert "echo-panel" in [s["id"] for s in MCPDiscovery(config).inventory()["servers"]]

        app = create_app(config, background=False)
        client = TestClient(app)

        # Navigation advertises the static-iframe app under static_navigation/static_mounts.
        listing = client.get("/api/mcp/packages").json()
        assert [row["id"] for row in listing["static_mounts"]] == ["echo-panel"]
        assert [row["id"] for row in listing["static_navigation"]] == ["echo-panel"]

        # Host page embeds iframe with strict sandbox (never allow-same-origin).
        host = client.get("/apps/echo-panel")
        assert host.status_code == 200
        assert 'sandbox="allow-scripts allow-forms"' in host.text
        assert "allow-same-origin" not in host.text
        match = re.search(r'capability:\s*"([^"]+)"', host.text)
        assert match, "host page must deliver capability token for postMessage handshake"
        capability = match.group(1)

        # Static assets carry strict CSP & nosniff; traversal and source maps are rejected.
        asset = client.get("/_mcp-ui/echo-panel/index.html")
        assert asset.status_code == 200
        assert "sandbox allow-scripts allow-forms" in asset.headers["content-security-policy"]
        assert asset.headers["x-content-type-options"] == "nosniff"
        assert client.get("/_mcp-ui/echo-panel/../mcp.yaml").status_code == 404
        assert client.get("/_mcp-ui/echo-panel/app.js.map").status_code == 404

        # Capability-authenticated API rejects missing/wrong tokens and undeclared tools.
        assert client.get("/api/mcp/ui/echo-panel/status").status_code == 401
        assert client.get("/api/mcp/ui/echo-panel/status",
                          headers={"X-MCP-Capability": "wrong"}).status_code == 401
        cap_headers = {"X-MCP-Capability": capability}
        status_resp = client.get("/api/mcp/ui/echo-panel/status", headers=cap_headers)
        assert status_resp.status_code == 200
        assert status_resp.json()["package"]["id"] == "echo-panel"
        assert status_resp.json()["service"]["state"] == "healthy"

        assert client.post("/api/mcp/ui/echo-panel/tool", headers=cap_headers,
                           json={"tool": "undeclared_tool", "arguments": {}}).status_code == 403

        # Invoke real MCP tools through capability proxy and verify persistence.
        added = client.post("/api/mcp/ui/echo-panel/tool", headers=cap_headers,
                            json={"tool": "panel_note_add", "arguments": {"text": "持久化验证"}})
        assert added.status_code == 200
        assert added.json()["is_error"] is False
        assert added.json()["result"]["text"] == "持久化验证"

        # Disable: service stops, page/assets/API all 404, navigation/discovery remove it, data stays.
        disabled = _run_cli(config.path, "mcp", "disable", "echo-panel")
        assert disabled["service"]["state"] == "disabled"
        assert client.get("/apps/echo-panel").status_code == 404
        assert client.get("/_mcp-ui/echo-panel/index.html").status_code == 404
        assert client.get("/api/mcp/ui/echo-panel/status", headers=cap_headers).status_code == 404
        assert client.get("/api/mcp/packages").json()["static_mounts"] == []
        assert "echo-panel" not in [s["id"] for s in MCPDiscovery(config).inventory()["servers"]]
        assert (config.data / "echo-panel" / "echo-panel.sqlite").is_file()

        # Re-enable: service restarts and SQLite notes are still intact!
        enabled = _run_cli(config.path, "mcp", "enable", "echo-panel")
        assert enabled["service"]["state"] == "healthy"
        host2 = client.get("/apps/echo-panel")
        cap2 = re.search(r'capability:\s*"([^"]+)"', host2.text).group(1)
        listed = client.post("/api/mcp/ui/echo-panel/tool",
                             headers={"X-MCP-Capability": cap2},
                             json={"tool": "panel_note_list", "arguments": {}})
        assert listed.status_code == 200
        assert [item["text"] for item in listed.json()["result"]["items"]] == ["持久化验证"]

        # Uninstall stops service, removes record, retains data.
        uninstalled = _run_cli(config.path, "mcp", "uninstall", "echo-panel")
        assert uninstalled["package"]["installed"] is False
        assert (config.data / "echo-panel" / "echo-panel.sqlite").is_file()
    finally:
        PackageRuntime(config, pkg).stop()


def test_three_first_party_packages_independent_gating_and_data_retention(config):
    registry = default_registry(config.data)
    assert sorted(registry.packages) == ["file-hub", "info-board", "knowledge"]
    kb_pkg = registry.packages["knowledge"]
    fh_pkg = registry.packages["file-hub"]
    ib_pkg = registry.packages["info-board"]

    app = create_app(config, background=False)
    client = TestClient(app)

    try:
        # Install info-board and write a post so we verify data retention across disable/uninstall.
        assert install_package(config, ib_pkg)["state"] == "healthy"
        board = InfoBoard(config.data / ib_pkg.data_dir)
        post = board.create("三包门控验证", "保留正文内容", ["d4"])

        # Enable ONLY info-board (disable knowledge and file-hub).
        assert activate(config, kb_pkg, enabled=False)["state"] == "disabled"
        assert activate(config, fh_pkg, enabled=False)["state"] == "disabled"
        nav_ids = [row["id"] for row in client.get("/api/mcp/packages").json()["navigation"]]
        assert nav_ids == ["info-board"]
        assert client.get("/info").status_code in {200, 503}
        assert client.get("/knowledge").status_code == 404
        assert client.get("/files").status_code == 404
        server_ids = [s["id"] for s in MCPDiscovery(config).inventory()["servers"]]
        assert "info-board" in server_ids
        assert "knowledge" not in server_ids and "file-hub" not in server_ids

        # Disable info-board, enable only file-hub.
        assert activate(config, ib_pkg, enabled=False)["state"] == "disabled"
        assert activate(config, fh_pkg, enabled=True)["state"] == "healthy"
        nav_ids = [row["id"] for row in client.get("/api/mcp/packages").json()["navigation"]]
        assert nav_ids == ["file-hub"]
        assert client.get("/files").status_code in {200, 503}
        assert client.get("/info").status_code == 404
        assert client.get("/knowledge").status_code == 404

        # Re-enable info-board and knowledge: all three appear and info-board post is intact.
        assert activate(config, kb_pkg, enabled=True)["state"] == "healthy"
        assert activate(config, ib_pkg, enabled=True)["state"] == "healthy"
        nav_ids = [row["id"] for row in client.get("/api/mcp/packages").json()["navigation"]]
        assert set(nav_ids) == {"knowledge", "file-hub", "info-board"}
        assert InfoBoard(config.data / ib_pkg.data_dir).get(post["id"])["body_markdown"] == "保留正文内容"
    finally:
        KnowledgeService(config).disable()
        FileHubService(config).disable()
        PackageRuntime(config, ib_pkg).disable()
