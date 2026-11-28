"""直授例外（P4）：用户 × 服务 二维表、继承格锁定、整集合写入。"""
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


def test_direct_grant_locks_inherited_services(config, monkeypatch):
    with _client(config, monkeypatch) as client:
        gov = client.app.state.governance
        admin = _admin_headers(client)
        domain = next(d for d in client.get("/api/v1/domains", headers=admin).json()
                      if d["code"] == "default")
        group = client.post("/api/v1/groups", headers=admin,
                            json={"domain_id": domain["id"], "kind": "service", "name": "G1"}).json()
        grouped = client.post("/api/v1/registry/services", headers=admin,
                              json={"domain_id": domain["id"], "name": "S-group",
                                    "group_id": group["id"], "endpoint": "https://example.invalid/g"}).json()
        open_service = client.post("/api/v1/registry/services", headers=admin,
                                   json={"domain_id": domain["id"], "name": "S-open",
                                         "endpoint": "https://example.invalid/o"}).json()

        user = client.post("/api/v1/users", headers=admin,
                           json={"username": "direct-user", "password": "member-pw"}).json()
        role = client.post("/api/v1/roles", headers=admin,
                           json={"name": "group-reader", "group_ids": [group["id"]]}).json()
        gov.add_membership(user["id"], domain["id"])
        gov.grant_role(user["id"], role["id"])

        page = client.get("/api/v1/service-access?limit=50", headers=admin).json()
        row = next(item for item in page["items"] if item["user"]["id"] == user["id"])
        states = {state["service_id"]: state for state in row["states"]}
        assert states[grouped["id"]]["locked"] is True
        assert states[grouped["id"]]["allowed"] is True
        assert states[open_service["id"]]["locked"] is False
        assert states[open_service["id"]]["allowed"] is False

        # 继承格不能单独授予。
        blocked = client.put(f"/api/v1/users/{user['id']}/service-permissions", headers=admin,
                             json={"service_ids": [grouped["id"]]})
        assert blocked.status_code == 409
        assert "角色" in blocked.json()["detail"]

        granted = client.put(f"/api/v1/users/{user['id']}/service-permissions", headers=admin,
                             json={"service_ids": [open_service["id"]]})
        assert granted.status_code == 200
        assert granted.json()["service_ids"] == [open_service["id"]]
        assert gov.store.service_permission_names(user["id"]) == {
            open_service["id"]: {"service.read", "tool.execute"}}

        # 乐观锁：expected 与当前直授集合不一致。
        stale = client.put(f"/api/v1/users/{user['id']}/service-permissions", headers=admin,
                           json={"service_ids": [], "expected": []})
        assert stale.status_code == 409

        cleared = client.put(f"/api/v1/users/{user['id']}/service-permissions", headers=admin,
                             json={"service_ids": [], "expected": [open_service["id"]]})
        assert cleared.status_code == 200
        assert gov.store.service_permission_names(user["id"]) == {}
