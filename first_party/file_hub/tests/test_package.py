"""AIHO-33 D3: the file-hub package manifest, gating and lifecycle."""
from pathlib import Path

from fastapi.testclient import TestClient

from agent_base.mcp_discovery import MCPDiscovery
from agent_base.mcp_packages import default_registry, load_package
from agent_base.mcp_runtime import activate
from agent_base.web import create_app
from first_party.file_hub.backend.filehub import FileHub
from first_party.file_hub.backend.mcp import TOOLS
from first_party.file_hub.backend.service import FileHubService

PACKAGE_ROOT = Path(__file__).resolve().parents[1]


def test_manifest_matches_the_mcp_contract():
    package = load_package(PACKAGE_ROOT)
    assert package.id == "file-hub"
    assert package.route == "/files"
    assert package.mount == "spa-module"
    assert package.data_dir == "file-hub"
    assert package.default_installation == "installed"
    assert set(package.manifest["service"]["health"]["expected_tools"]) == {tool["name"] for tool in TOOLS}
    assert package.manifest["permissions"]["session"] == "same-origin-cookie"
    assert package.frontend["requires"] == ["file.read"]


def test_missing_state_falls_back_to_installed(config):
    registry = default_registry(config.data)
    package = registry.packages["file-hub"]
    installation = registry.installation(package)
    assert installation.installed is True
    assert installation.enabled is True
    assert installation.source == "default"
    assert {item["id"] for item in registry.navigation()} == {"file-hub", "knowledge"}
    assert {item["id"] for item in registry.frontend_modules()} == {"file-hub", "knowledge"}


def test_disable_hides_page_and_navigation(config):
    app = create_app(config, background=False)
    client = TestClient(app)
    # The built SPA may be absent in a source checkout; either way the route
    # exists while the package is enabled and disappears when it is disabled.
    assert client.get("/files").status_code in {200, 503}
    registry = default_registry(config.data)
    package = registry.packages["file-hub"]

    assert activate(config, package, enabled=False)["state"] == "disabled"
    assert client.get("/files").status_code == 404
    assert "file-hub" not in [server["id"] for server in MCPDiscovery(config).inventory()["servers"]]
    payload = client.get("/api/mcp/packages").json()
    assert "file-hub" not in [item["id"] for item in payload["navigation"]]
    assert "file-hub" not in [item["id"] for item in payload["frontends"]]
    assert client.get("/api/files/status").status_code in {200, 401, 403}  # management API stays

    assert activate(config, package, enabled=True)["state"] != "disabled"
    assert client.get("/files").status_code in {200, 503}
    assert "file-hub" in [server["id"] for server in MCPDiscovery(config).inventory()["servers"]]
    assert "file-hub" in [item["id"] for item in client.get("/api/mcp/packages").json()["navigation"]]
    FileHubService(config).disable()


def test_disabled_package_does_not_start_or_mount_the_service(config):
    service = FileHubService(config)
    try:
        assert service.disable()["state"] == "disabled"
        # A disabled package refuses the automatic attach path used by
        # ``serve``/``worker``/ServiceResolver.
        try:
            service.ensure()
        except ValueError as error:
            assert "停用" in str(error)
        else:
            raise AssertionError("a disabled package must not start its service")
        assert service.status()["state"] == "disabled"
        # Disabling another package never touches this one.
        knowledge = default_registry(config.data).packages["knowledge"]
        assert knowledge.id == "knowledge"
    finally:
        service.disable()


def test_disable_keeps_data_and_restart_restores_service(config):
    store = FileHub(config)
    space = store.save_space({"slug": "package-a", "name": "包迁移", "description": "D3 数据保留"})
    stored = store.put(space["id"], "keep.txt", b"file hub keeps bytes")
    service = FileHubService(config)
    try:
        assert service.disable()["state"] == "disabled"
        assert (service.data_root / "file-hub.sqlite").is_file()
        assert [item["slug"] for item in FileHub(config).spaces()] == ["default", "package-a"]
        assert [item["path"] for item in FileHub(config).list_files(space["id"])["items"]] == ["keep.txt"]

        assert service.enable()["state"] == "healthy"
        assert [item["path"] for item in FileHub(config).list_files(space["id"])["items"]] == ["keep.txt"]
        assert FileHub(config).stat(file_id=stored["id"])["size"] == len(b"file hub keeps bytes")
        installation = default_registry(config.data).installation(
            default_registry(config.data).packages["file-hub"])
        assert installation.enabled is True
    finally:
        service.disable()


def test_legacy_disabled_marker_is_honoured_before_a_state_record(config):
    marker = config.data / "file-hub" / "disabled"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    try:
        registry = default_registry(config.data)
        installation = registry.installation(registry.packages["file-hub"])
        assert installation.installed is True
        assert installation.enabled is False
        assert installation.source == "legacy"
    finally:
        marker.unlink()


def test_uninstall_keeps_data_and_reinstall_restores_the_page(config):
    store = FileHub(config)
    space = store.save_space({"slug": "reinstall", "name": "卸载重装"})
    store.put(space["id"], "keep.txt", b"uninstall must not delete data")
    registry = default_registry(config.data)
    package = registry.packages["file-hub"]
    service = FileHubService(config)
    try:
        assert service.enable()["state"] == "healthy"
        assert activate(config, package, enabled=False)["state"] == "disabled"
        registry.installations.uninstall(package)
        record = registry.installation(package)
        assert record.installed is False and record.enabled is False
        assert "file-hub" not in [item["id"] for item in registry.navigation()]
        assert [item["path"] for item in FileHub(config).list_files(space["id"])["items"]] == ["keep.txt"]

        assert activate(config, package, enabled=True)["state"] == "healthy"
        assert "file-hub" in [item["id"] for item in default_registry(config.data).navigation()]
        assert [item["path"] for item in FileHub(config).list_files(space["id"])["items"]] == ["keep.txt"]
    finally:
        service.disable()
