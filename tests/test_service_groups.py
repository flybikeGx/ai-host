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
