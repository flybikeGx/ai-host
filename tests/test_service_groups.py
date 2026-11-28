"""服务与分组（P2）：分组列表成员计数、服务改组、域归属校验、跨域分组。"""
from __future__ import annotations

from fastapi.testclient import TestClient


def _client(config, monkeypatch):
    monkeypatch.setenv("AGENT_BASE_ADMIN_PASSWORD", "fixture-admin-pw")
    from agent_base.web import create_app
    return TestClient(create_app(config, background=False))


def _admin_headers(client):
    token = client.post("/api/v1/auth/login",
                        json={"username": "admin", "password": "fixture-admin-pw"}).json()["token"]
    return {"Authorization": "Bearer " + token}


def test_groups_report_members_and_enforce_domain(config, monkeypatch):
    with _client(config, monkeypatch) as client:
        admin = _admin_headers(client)
        domains = client.get("/api/v1/domains", headers=admin).json()
        d1 = next(d for d in domains if d["code"] == "default")
        d2 = client.post("/api/v1/domains", headers=admin,
                         json={"code": "team", "name": "团队域"}).json()

        g1 = client.post("/api/v1/groups", headers=admin,
                         json={"domain_id": d1["id"], "kind": "service", "name": "G1"}).json()
        g2 = client.post("/api/v1/groups", headers=admin,
                         json={"domain_id": d2["id"], "kind": "service", "name": "G2"}).json()
        cross = client.post("/api/v1/groups", headers=admin,
                            json={"kind": "service", "name": "跨域组"}).json()
        service = client.post("/api/v1/registry/services", headers=admin,
                              json={"domain_id": d1["id"], "name": "S1",
                                    "endpoint": "https://example.invalid/1"}).json()

        moved = client.patch(f"/api/v1/registry/services/{service['id']}", headers=admin,
                             json={"group_id": g1["id"]})
        assert moved.status_code == 200 and moved.json()["group_id"] == g1["id"]

        groups = {group["name"]: group for group in client.get("/api/v1/groups", headers=admin).json()}
        assert groups["G1"]["member_count"] == 1
        assert groups["G2"]["member_count"] == 0

        # 域内分组不能挂到别的域的服务上；跨域分组可以。
        assert client.patch(f"/api/v1/registry/services/{service['id']}", headers=admin,
                            json={"group_id": g2["id"]}).status_code == 400
        assert client.patch(f"/api/v1/registry/services/{service['id']}", headers=admin,
                            json={"group_id": cross["id"]}).status_code == 200

        groups = {group["name"]: group for group in client.get("/api/v1/groups", headers=admin).json()}
        assert groups["跨域组"]["member_count"] == 1
        assert groups["G1"]["member_count"] == 0

        # 清空分组。
        assert client.patch(f"/api/v1/registry/services/{service['id']}", headers=admin,
                            json={"group_id": None}).status_code == 200


def test_service_can_belong_to_multiple_groups(config, monkeypatch):
    with _client(config, monkeypatch) as client:
        gov = client.app.state.governance
        admin = _admin_headers(client)
        domain = next(d for d in client.get("/api/v1/domains", headers=admin).json()
                      if d["code"] == "default")
        g1 = client.post("/api/v1/groups", headers=admin,
                         json={"domain_id": domain["id"], "kind": "service", "name": "G1"}).json()
        g2 = client.post("/api/v1/groups", headers=admin,
                         json={"domain_id": domain["id"], "kind": "service", "name": "G2"}).json()

        created = client.post("/api/v1/registry/services", headers=admin,
                              json={"domain_id": domain["id"], "name": "multi",
                                    "group_ids": [g1["id"], g2["id"]],
                                    "endpoint": "https://example.invalid/m"}).json()
        assert sorted(created["group_ids"]) == sorted([g1["id"], g2["id"]])

        listed = client.get("/api/v1/registry/services", headers=admin).json()
        service = next(item for item in listed if item["id"] == created["id"])
        assert sorted(service["group_ids"]) == sorted([g1["id"], g2["id"]])

        groups = {group["name"]: group for group in client.get("/api/v1/groups", headers=admin).json()}
        assert groups["G1"]["member_count"] == 1 and groups["G2"]["member_count"] == 1

        # 从单个组移除只影响该组，服务仍保留在另一个组。
        assert client.delete(f"/api/v1/groups/{g2['id']}/members/{created['id']}",
                             headers=admin).status_code == 200
        service = gov.store.get_service(created["id"])
        assert service["group_ids"] == [g1["id"]]

        # 全量替换为单组，兼容旧调用。
        patched = client.patch(f"/api/v1/registry/services/{created['id']}", headers=admin,
                               json={"group_id": g2["id"]})
        assert patched.status_code == 200
        assert patched.json()["group_ids"] == [g2["id"]]

        # 删除所在分组后，服务回到未分组而不是被删。
        assert client.delete(f"/api/v1/groups/{g2['id']}", headers=admin).status_code == 200
        assert gov.store.get_service(created["id"])["group_ids"] == []


def test_multi_group_service_is_visible_through_either_group(config):
    from agent_base.governance.registry import ServiceRegistry
    from agent_base.governance.service import Governance
    from agent_base.identity import Identity

    gov = Governance(config)
    gov.bootstrap(admin_password="pw")
    domain = gov.list_domains()[0]
    registry = ServiceRegistry(gov.store)
    g1 = gov.create_group(domain["id"], "service", "G1")
    g2 = gov.create_group(domain["id"], "service", "G2")
    service = registry.register(domain["id"], "multi", group_ids=[g1["id"], g2["id"]],
                                endpoint="https://example.invalid/m")

    def person(name, group_ids):
        role = gov.create_role(f"{name}-role", group_ids=group_ids)
        user = gov.create_user(name, password="pw")
        gov.add_membership(user["id"], domain["id"])
        gov.grant_role(user["id"], role["id"])
        return Identity(user["id"], name, "person", False, domain["id"],
                        frozenset({domain["id"]}), domain["id"],
                        frozenset(gov.effective_permissions(user["id"], domain["id"])), "jwt")

    assert {item["id"] for item in registry.visible(person("via-g1", [g1["id"]]))} == {service["id"]}
    assert {item["id"] for item in registry.visible(person("via-g2", [g2["id"]]))} == {service["id"]}
    assert registry.visible(person("via-none", [])) == []
