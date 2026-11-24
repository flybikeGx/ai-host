"""First-party MCP package lifecycle adapters.

AIHO-33 D2 ships the knowledge package as the first real adapter: a package
toggle writes the installation record and then drives the package's process
manager. The remaining packages move to the manifest-declared
``service.runtime.argv`` runtime in D3; until then a package without an adapter
still records installed/enabled state so navigation and routes gate correctly.
"""
from __future__ import annotations

from .mcp_packages import McpPackage, PackageRegistry, default_registry


def adapter(config, package: McpPackage):
    """Return the package's process-manager adapter, when one exists."""
    if package.id == "knowledge":
        from first_party.knowledge.backend.service import KnowledgeService
        return KnowledgeService(config)
    if package.id == "file-hub":
        from first_party.file_hub.backend.service import FileHubService
        return FileHubService(config)
    return None


def activate(config, package: McpPackage, *, enabled: bool) -> dict:
    """Enable or disable one package and return the observed service state."""
    registry: PackageRegistry = default_registry(config.data)
    if enabled and not registry.installation(package).installed:
        registry.installations.install(package)
    manager = adapter(config, package)
    if manager is None:
        if enabled:
            registry.installations.enable(package)
        else:
            registry.installations.disable(package)
        return {"state": "enabled" if enabled else "disabled"}
    try:
        status = manager.enable() if enabled else manager.disable()
    except ValueError as error:
        # State is written before the process start; a failed start leaves the
        # package enabled so the operator can retry or disable it explicitly.
        return {"state": "error", "error": str(error)[:400]}
    return status
