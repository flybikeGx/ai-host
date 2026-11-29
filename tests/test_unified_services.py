"""统一服务视图（P0）：知识库 + 注册服务，按当前身份只读聚合。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from permission_demo_data import DEMO_USER_PASSWORD, ensure_demo  # noqa: E402

ADMIN_PASSWORD = "fixture-admin-pw"


@pytest.fixture
def unified(config, monkeypatch):
    monkeypatch.setenv("AGENT_BASE_UNIFIED_SERVICES", "1")
    monkeypatch.setenv("AGENT_BASE_ADMIN_PASSWORD", ADMIN_PASSWORD)
    from agent_base.web import create_app
    app = create_app(config, background=False)
    ensure_demo(app.state.governance)
    with TestClient(app) as client:
        yield client


def _login(client, username, password=DEMO_USER_PASSWORD, domain_id=None):
    response = client.post("/api/v1/auth/login",
                           json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    headers = {"Authorization": "Bearer " + response.json()["token"]}
    if domain_id:
        headers["x-domain-id"] = domain_id
    return headers


def _names(client, headers):
    data = client.get("/api/v1/services/visible", headers=headers).json()
    return {item["title"] for item in data["services"]}


def test_visible_services_requires_login(unified):
    assert unified.get("/api/v1/services/visible").status_code == 401


def test_visible_services_filters_per_identity(unified):
    admin = _login(unified, "admin", ADMIN_PASSWORD)
    data = unified.get("/api/v1/services/visible", headers=admin).json()
    assert data["enabled"] is True
    assert data["counts"] == {"total": 9, "knowledge": 1, "mcp": 8}
    assert {item["type"] for item in data["services"]} == {"knowledge", "mcp"}
    knowledge = next(item for item in data["services"] if item["type"] == "knowledge")
    assert knowledge["title"] == "项目知识库" and knowledge["href"] == "/knowledge"
    assert "knowledge_search" in knowledge["tools"]

    assert _names(unified, _login(unified, "zhangwei")) == {
        "项目知识库", "pay-gateway", "refund-center", "risk-scan"}
    assert _names(unified, _login(unified, "liuyang",
                                  domain_id=next(d["id"] for d in
                                                 unified.get("/api/v1/domains", headers=admin).json()
                                                 if d["code"] == "data-platform"))) == {
        "项目知识库", "report-export", "report-sql", "shared-vault"}

    # 服务账号不能浏览服务目录。
    created = unified.post("/api/v1/users", headers=admin, json={
        "username": "svc-visible", "user_type": "service"})
    assert created.status_code == 201
    token = unified.post("/api/v1/auth/api-key", json={"key": created.json()["api_key"]}).json()["token"]
    assert _names(unified, {"Authorization": "Bearer " + token}) == set()


def test_me_exposes_unified_flag(unified):
    me = unified.get("/api/v1/me", headers=_login(unified, "zhangwei")).json()
    assert me["unified_services"] is True
    assert "service.read" in next(domain for domain in me["domains"]
                                  if domain["code"] == "default")["permissions"]


def test_visible_services_flag_off(config, monkeypatch):
    monkeypatch.delenv("AGENT_BASE_UNIFIED_SERVICES", raising=False)
    monkeypatch.setenv("AGENT_BASE_ADMIN_PASSWORD", ADMIN_PASSWORD)
    from agent_base.web import create_app
    with TestClient(create_app(config, background=False)) as client:
        token = client.post("/api/v1/auth/login",
                            json={"username": "admin", "password": ADMIN_PASSWORD}).json()["token"]
        headers = {"Authorization": "Bearer " + token}
        assert client.get("/api/v1/services/visible", headers=headers).status_code == 404
        assert client.get("/api/v1/me", headers=headers).json()["unified_services"] is False


def test_deployment_groups_control_visible_deployments(config, unified):
    from agent_base.service_store import ServiceStore
    client = unified
    admin = _login(client, "admin", ADMIN_PASSWORD)
    store = ServiceStore(config.data)
    if store.deployment("ticket-center") is None:
        store.create_deployment("ticket-center", service_id="ticket-center", mode="external",
                                config={"title": "工单中心", "tools": ["ticket_search"]})
    gov = client.app.state.governance
    group = next(item for item in gov.list_groups() if item["name"] == "工单服务组")
    assert client.put("/api/v1/deployments/ticket-center/groups", headers=admin,
                      json={"group_ids": [group["id"]]}).status_code == 200

    admin_data = client.get("/api/v1/services/visible", headers=admin).json()
    deployment = next(item for item in admin_data["services"]
                      if item["source"] == "deployment")
    assert deployment["title"] == "工单中心"
    assert deployment["group_names"] == ["工单服务组"]

    # 没有工单组覆盖的支付运营看不到部署。
    assert "工单中心" not in _names(client, _login(client, "zhangwei"))
    # 客服专员有工单组，能在统一视图看到部署。
    assert "工单中心" in _names(client, _login(client, "wangfang"))

    # 管理端原有的部署区块会自己展示部署，可用 exclude_sources 避免重复。
    excluded = client.get("/api/v1/services/visible?exclude_sources=deployment",
                          headers=admin).json()
    assert all(item["source"] != "deployment" for item in excluded["services"])
    assert excluded["counts"]["total"] == admin_data["counts"]["total"] - 1


def test_deployment_group_api_permissions_and_validation(unified, config):
    from agent_base.service_store import ServiceStore
    client = unified
    admin = _login(client, "admin", ADMIN_PASSWORD)
    store = ServiceStore(config.data)
    if store.deployment("ticket-center") is None:
        store.create_deployment("ticket-center", service_id="ticket-center", mode="external",
                                config={"title": "工单中心"})
    gov = client.app.state.governance
    agent_group = next(item for item in gov.list_groups() if item["kind"] == "agent")
    denied = client.put("/api/v1/deployments/ticket-center/groups",
                        headers=_login(client, "zhangwei"),
                        json={"group_ids": []})
    assert denied.status_code == 403
    invalid = client.put("/api/v1/deployments/ticket-center/groups", headers=admin,
                         json={"group_ids": [agent_group["id"]]})
    assert invalid.status_code == 400
    missing = client.put("/api/v1/deployments/not-there/groups", headers=admin,
                         json={"group_ids": []})
    assert missing.status_code == 404
