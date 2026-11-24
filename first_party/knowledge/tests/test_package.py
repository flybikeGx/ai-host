"""AIHO-33 D2: the knowledge package manifest, gating and lifecycle."""
from pathlib import Path

from fastapi.testclient import TestClient

from agent_base.mcp_discovery import MCPDiscovery
from agent_base.mcp_packages import default_registry, load_package
from agent_base.mcp_runtime import activate
from agent_base.web import create_app
from first_party.knowledge.backend.knowledge import Knowledge
from first_party.knowledge.backend.mcp import TOOLS
from first_party.knowledge.backend.service import KnowledgeService

PACKAGE_ROOT = Path(__file__).resolve().parents[1]


def test_manifest_matches_the_mcp_contract():
    package = load_package(PACKAGE_ROOT)
    assert package.id == "knowledge"
    assert package.route == "/knowledge"
    assert package.mount == "spa-module"
    assert package.data_dir == "knowledge"
    assert package.default_installation == "installed"
    assert set(package.manifest["service"]["health"]["expected_tools"]) == {tool["name"] for tool in TOOLS}
    assert package.manifest["permissions"]["session"] == "same-origin-cookie"


def test_missing_state_falls_back_to_installed(config):
    registry = default_registry(config.data)
    package = registry.packages["knowledge"]
    installation = registry.installation(package)
    assert installation.installed is True
    assert installation.enabled is True
    assert installation.source == "default"
    assert "knowledge" in [item["id"] for item in registry.navigation()]
    assert "knowledge" in [item["id"] for item in registry.frontend_modules()]


def test_disable_hides_page_and_navigation(config):
    app = create_app(config, background=False)
    client = TestClient(app)
    # The built SPA may be absent in a source checkout; either way the route
    # exists while the package is enabled and disappears when it is disabled.
    assert client.get("/knowledge").status_code in {200, 503}
    registry = default_registry(config.data)
    package = registry.packages["knowledge"]

    assert activate(config, package, enabled=False)["state"] == "disabled"
    assert client.get("/knowledge").status_code == 404
    assert "knowledge" not in [server["id"] for server in MCPDiscovery(config).inventory()["servers"]]
    payload = client.get("/api/mcp/packages").json()
    assert "knowledge" not in [item["id"] for item in payload["navigation"]]
    assert "knowledge" not in [item["id"] for item in payload["frontends"]]
    assert client.get("/api/knowledge/status").status_code == 200  # management API stays

    assert activate(config, package, enabled=True)["state"] != "disabled"
    assert client.get("/knowledge").status_code in {200, 503}
    assert "knowledge" in [server["id"] for server in MCPDiscovery(config).inventory()["servers"]]
    assert "knowledge" in [item["id"] for item in client.get("/api/mcp/packages").json()["navigation"]]
    KnowledgeService(config).disable()


def test_disable_keeps_data_and_restart_restores_service(config):
    store = Knowledge(config)
    namespace = store.save_namespace({"slug": "package-a", "name": "包迁移", "description": "D2 数据保留"})
    service = KnowledgeService(config)
    try:
        assert service.disable()["state"] == "disabled"
        assert (service.data_root / "knowledge.sqlite").is_file()
        assert [item["id"] for item in Knowledge(config).namespaces()] == [namespace["id"]]

        assert service.enable()["state"] == "healthy"
        assert [item["id"] for item in Knowledge(config).namespaces()] == [namespace["id"]]
        assert default_registry(config.data).installation(
            default_registry(config.data).packages["knowledge"]).enabled is True
    finally:
        service.disable()


def test_legacy_disabled_marker_is_honoured_before_a_state_record(config):
    marker = config.data / "knowledge" / "disabled"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    try:
        registry = default_registry(config.data)
        installation = registry.installation(registry.packages["knowledge"])
        assert installation.installed is True
        assert installation.enabled is False
        assert installation.source == "legacy"
    finally:
        marker.unlink()
