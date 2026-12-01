"""成员授权（P3）：用户分页/搜索、角色与域成员的幂等集合写入、乐观锁与管理员边界。"""
from __future__ import annotations

from fastapi.testclient import TestClient


def _client(config, monkeypatch):
    monkeypatch.setenv("AGENT_BASE_ADMIN_PASSWORD", "fixture-admin-pw")
    from agent_base.web import create_app
    return TestClient(create_app(config, background=False))


def _headers(client, username="admin", password="fixture-admin-pw", domain=None):
    token = client.post("/api/v1/auth/login",
                        json={"username": username, "password": password}).json()["token"]
    headers = {"Authorization": "Bearer " + token}
    if domain:
        headers["x-domain-id"] = domain
    return headers


def test_user_pagination_search_and_roles(config, monkeypatch):
    with _client(config, monkeypatch) as client:
        admin = _headers(client)
        domain = next(d for d in client.get("/api/v1/domains", headers=admin).json()
                      if d["code"] == "default")
        roles = {role["name"]: role for role in client.get("/api/v1/roles", headers=admin).json()}
        for name in ("alpha", "bravo", "charlie"):
            client.post("/api/v1/users", headers=admin,
                        json={"username": name, "password": name + "-pw", "display_name": name.upper()})
        target = client.post("/api/v1/users", headers=admin,
                             json={"username": "w000123", "password": "member-pw",
                                   "display_name": "王伟"}).json()
        client.put(f"/api/v1/users/{target['id']}/roles", headers=admin,
                   json={"role_ids": [roles["viewer"]["id"]]})

        page = client.get("/api/v1/users?limit=2&offset=0", headers=admin).json()
        assert page["total"] == 5 and len(page["items"]) == 2  # 含 bootstrap admin
        assert page["limit"] == 2 and page["offset"] == 0

        found = client.get("/api/v1/users?q=w000123", headers=admin).json()
        assert found["total"] == 1
        user = found["items"][0]
        assert user["display_name"] == "王伟"
        assert [role["name"] for role in user["roles"]] == ["viewer"]
        assert user["domain_ids"] == [domain["id"]]  # 新建账号自动归属默认域


def test_put_user_roles_is_idempotent_set_write(config, monkeypatch):
    with _client(config, monkeypatch) as client:
        gov = client.app.state.governance
        admin = _headers(client)
        roles = {role["name"]: role for role in client.get("/api/v1/roles", headers=admin).json()}
        user = client.post("/api/v1/users", headers=admin,
                           json={"username": "grantee", "password": "grantee-pw"}).json()

        first = client.put(f"/api/v1/users/{user['id']}/roles", headers=admin,
                           json={"role_ids": [roles["viewer"]["id"]]})
        assert first.status_code == 200
        assert first.json()["role_ids"] == [roles["viewer"]["id"]]
        grant_id = gov.store.list_user_roles(user["id"])[0]["id"]

        again = client.put(f"/api/v1/users/{user['id']}/roles", headers=admin,
                           json={"role_ids": [roles["viewer"]["id"]],
                                 "expected": [roles["viewer"]["id"]]})
        assert again.status_code == 200
        assert gov.store.list_user_roles(user["id"])[0]["id"] == grant_id  # 未变化不重建

        stale = client.put(f"/api/v1/users/{user['id']}/roles", headers=admin,
                           json={"role_ids": [], "expected": []})
        assert stale.status_code == 409

        cleared = client.put(f"/api/v1/users/{user['id']}/roles", headers=admin,
                             json={"role_ids": [], "expected": [roles["viewer"]["id"]]})
        assert cleared.status_code == 200
        assert gov.store.list_user_roles(user["id"]) == []


def test_user_roles_self_edit_and_admin_guard(config, monkeypatch):
    with _client(config, monkeypatch) as client:
        gov = client.app.state.governance
        admin = _headers(client)
        admin_user = gov.store.get_user_by_username("admin")
        roles = {role["name"]: role for role in client.get("/api/v1/roles", headers=admin).json()}

        assert client.put(f"/api/v1/users/{admin_user['id']}/roles", headers=admin,
                          json={"role_ids": [roles["platform_admin"]["id"]]}).status_code == 403

        domain = next(d for d in client.get("/api/v1/domains", headers=admin).json()
                      if d["code"] == "default")
        manager = client.post("/api/v1/users", headers=admin,
                              json={"username": "manager", "password": "manager-pw"}).json()
        gov.add_membership(manager["id"], domain["id"])
        gov.grant_role(manager["id"], roles["domain_admin"]["id"], domain_id=domain["id"])
        manager_h = _headers(client, "manager", "manager-pw", domain["id"])
        target = client.post("/api/v1/users", headers=admin,
                             json={"username": "promote-me", "password": "target-pw",
                                   "home_domain_id": domain["id"]}).json()

        denied = client.put(f"/api/v1/users/{target['id']}/roles", headers=manager_h,
                            json={"role_ids": [roles["platform_admin"]["id"]]})
        assert denied.status_code == 403
        allowed = client.put(f"/api/v1/users/{target['id']}/roles", headers=manager_h,
                             json={"role_ids": [roles["viewer"]["id"]]})
        assert allowed.status_code == 200


def test_put_user_domains_set_write_and_home_fallback(config, monkeypatch):
    with _client(config, monkeypatch) as client:
        gov = client.app.state.governance
        admin = _headers(client)
        domains = client.get("/api/v1/domains", headers=admin).json()
        d1 = next(d for d in domains if d["code"] == "default")
        d2 = client.post("/api/v1/domains", headers=admin,
                         json={"code": "team", "name": "团队域"}).json()
        user = client.post("/api/v1/users", headers=admin,
                           json={"username": "domains-user", "password": "member-pw",
                                 "home_domain_id": d1["id"]}).json()

        added = client.put(f"/api/v1/users/{user['id']}/domains", headers=admin,
                           json={"domain_ids": [d1["id"], d2["id"]]})
        assert added.status_code == 200
        assert set(added.json()["domain_ids"]) == {d1["id"], d2["id"]}

        removed = client.put(f"/api/v1/users/{user['id']}/domains", headers=admin,
                             json={"domain_ids": [d2["id"]],
                                   "expected": sorted([d1["id"], d2["id"]])})
        assert removed.status_code == 200
        assert removed.json()["domain_ids"] == [d2["id"]]
        assert gov.store.get_user(user["id"])["home_domain_id"] == d2["id"]
