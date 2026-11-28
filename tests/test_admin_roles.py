"""角色矩阵 API（P1）：全量替换、乐观锁、内置只读、删除引用保护、管理员角色授权边界。"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from agent_base.governance.service import Governance


def _client(config, monkeypatch):
    monkeypatch.setenv("AGENT_BASE_ADMIN_PASSWORD", "fixture-admin-pw")
    from agent_base.web import create_app
    return TestClient(create_app(config, background=False))


def _admin_headers(client):
    token = client.post("/api/v1/auth/login",
                        json={"username": "admin", "password": "fixture-admin-pw"}).json()["token"]
    return {"Authorization": "Bearer " + token}


def test_role_matrix_full_replace_with_optimistic_lock(config, monkeypatch):
    with _client(config, monkeypatch) as client:
        gov = client.app.state.governance
        admin = _admin_headers(client)
        domain = next(d for d in client.get("/api/v1/domains", headers=admin).json()
                      if d["code"] == "default")
        group = client.post("/api/v1/groups", headers=admin,
                            json={"domain_id": domain["id"], "kind": "service", "name": "G1"}).json()
        role = client.post("/api/v1/roles", headers=admin,
                           json={"name": "ops", "permissions": ["task.read"]}).json()
        assert role["group_ids"] == []

        patched = client.patch(f"/api/v1/roles/{role['id']}", headers=admin, json={
            "permissions": ["task.read", "file.read"],
            "group_ids": [group["id"]],
            "expected": {"permissions": ["task.read"], "group_ids": []},
        })
        assert patched.status_code == 200
        body = patched.json()
        assert sorted(body["permissions"]) == ["file.read", "task.read"]
        assert body["group_ids"] == [group["id"]]
        # 组开关展开为 v1 二元权限
        assert gov.store.list_role_group_permissions(role["id"]) == [
            {"group_id": group["id"], "permission": "service.read"},
            {"group_id": group["id"], "permission": "tool.execute"},
        ]

        stale = client.patch(f"/api/v1/roles/{role['id']}", headers=admin, json={
            "permissions": [], "expected": {"permissions": ["task.read"], "group_ids": []}})
        assert stale.status_code == 409

        listed = client.get("/api/v1/roles", headers=admin).json()
        row = next(item for item in listed if item["id"] == role["id"])
        assert row["group_ids"] == [group["id"]]
        assert row["group_permissions"][0]["kind"] == "service"

        assert client.delete(f"/api/v1/roles/{role['id']}", headers=admin).status_code == 200
        assert all(item["id"] != role["id"]
                   for item in client.get("/api/v1/roles", headers=admin).json())


def test_builtin_role_is_read_only(config, monkeypatch):
    with _client(config, monkeypatch) as client:
        admin = _admin_headers(client)
        viewer = next(r for r in client.get("/api/v1/roles", headers=admin).json()
                      if r["name"] == "viewer")
        denied = client.patch(f"/api/v1/roles/{viewer['id']}", headers=admin,
                              json={"permissions": ["task.read"]})
        assert denied.status_code == 400
        assert "内置角色" in denied.json()["detail"]
        assert client.delete(f"/api/v1/roles/{viewer['id']}", headers=admin).status_code == 400
        # 描述仍可改
        assert client.patch(f"/api/v1/roles/{viewer['id']}", headers=admin,
                            json={"description": "只读成员"}).status_code == 200


def test_delete_role_blocked_while_in_use(config, monkeypatch):
    with _client(config, monkeypatch) as client:
        gov = client.app.state.governance
        admin = _admin_headers(client)
        role = client.post("/api/v1/roles", headers=admin,
                           json={"name": "temp", "permissions": ["task.read"]}).json()
        user = client.post("/api/v1/users", headers=admin,
                           json={"username": "temp-user", "password": "temp-user-pw"}).json()
        grant = client.post("/api/v1/grants/roles", headers=admin,
                            json={"user_id": user["id"], "role_id": role["id"]}).json()

        blocked = client.delete(f"/api/v1/roles/{role['id']}", headers=admin)
        assert blocked.status_code == 409
        assert "不能删除" in blocked.json()["detail"]

        client.delete(f"/api/v1/grants/roles/{grant['id']}", headers=admin)
        assert client.delete(f"/api/v1/roles/{role['id']}", headers=admin).status_code == 200
        with pytest.raises(ValueError):
            gov.store.get_role(role["id"])


def test_admin_role_edit_requires_platform_admin(config, monkeypatch):
    with _client(config, monkeypatch) as client:
        gov = client.app.state.governance
        admin = _admin_headers(client)
        domain = next(d for d in client.get("/api/v1/domains", headers=admin).json()
                      if d["code"] == "default")
        manager = client.post("/api/v1/users", headers=admin,
                              json={"username": "role-manager", "password": "manager-pw"}).json()
        domain_admin = gov.store.get_role_by_name("domain_admin")
        gov.add_membership(manager["id"], domain["id"])
        gov.grant_role(manager["id"], domain_admin["id"], domain_id=domain["id"])

        token = client.post("/api/v1/auth/login",
                            json={"username": "role-manager", "password": "manager-pw"}).json()["token"]
        manager_h = {"Authorization": "Bearer " + token, "x-domain-id": domain["id"]}
        platform = next(r for r in client.get("/api/v1/roles", headers=admin).json()
                        if r["name"] == "platform_admin")

        # 普通域管理员不能改管理员角色的权限，也不能新建管理员角色。
        assert client.patch(f"/api/v1/roles/{platform['id']}", headers=manager_h,
                            json={"description": "x"}).status_code == 403
        assert client.post("/api/v1/roles", headers=manager_h,
                           json={"name": "shadow-admin", "permissions": ["user.manage"]}
                           ).status_code == 403
        # 业务角色可以自由编辑。
        viewer = next(r for r in client.get("/api/v1/roles", headers=admin).json()
                      if r["name"] == "viewer")
        # 内置角色的描述可改，权限不可改（上面已覆盖）。
        assert client.patch(f"/api/v1/roles/{viewer['id']}", headers=manager_h,
                            json={"description": "业务只读"}).status_code == 200
        custom = client.post("/api/v1/roles", headers=manager_h,
                             json={"name": "biz", "permissions": ["task.read"]})
        assert custom.status_code == 201
