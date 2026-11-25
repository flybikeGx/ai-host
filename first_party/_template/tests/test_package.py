"""Minimal manifest test scaffold copied by ``agent-base mcp new``."""
from pathlib import Path

from agent_base.mcp_packages import load_package

PACKAGE_ROOT = Path(__file__).resolve().parents[1]


def test_package_manifest_is_valid():
    package = load_package(PACKAGE_ROOT)
    assert package.id == "example-package"
    assert package.route == "/example"
    assert package.manifest["service"]["health"]["expected_tools"] == ["echo"]
