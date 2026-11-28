"""SSO 部门 → 角色映射（P5）：首次建号命中、回落、字段缺失、管理员边界。"""
from __future__ import annotations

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


def test_first_login_uses_department_mapping(config):
    gov = Governance(config)
    gov.bootstrap(admin_password="pw")
    role = gov.create_role("dept-dev", permissions=["task.read"])
    gov.store.create_idp_group_mapping("department", "研发部", role["id"])

    session = gov.login_with_identity({"w3account": "w100001", "department": "研发部",
                                       "name": "李娜", "region": "g"})
    user = session["user"]
    assert user["display_name"] == "李娜"
    grants = gov.store.list_user_roles(user["id"])
    assert [grant["role_name"] for grant in grants] == ["dept-dev"]
    assert grants[0]["source"] == "idp"
    assert grants[0]["source_ref"] == "研发部"
    assert gov.store.unmatched_departments() == []


def test_unmapped_department_falls_back_and_is_reported(config):
    gov = Governance(config)
    gov.bootstrap(admin_password="pw")
    role = gov.create_role("dept-dev", permissions=["task.read"])
    gov.store.create_idp_group_mapping("department", "研发部", role["id"])

    user = gov.login_with_identity({"w3account": "w100002", "department": "未知部",
                                    "name": "王伟"})["user"]
    grants = gov.store.list_user_roles(user["id"])
    assert [grant["role_name"] for grant in grants] == ["viewer"]
    assert grants[0]["source"] == "system"
    assert gov.store.unmatched_departments() == [{"department": "未知部", "count": 1}]


def test_unavailable_userinfo_skips_mapping(config):
    gov = Governance(config)
    gov.bootstrap(admin_password="pw")
    role = gov.create_role("dept-dev", permissions=["task.read"])
    gov.store.create_idp_group_mapping("department", "研发部", role["id"])

    user = gov.login_with_identity({"w3account": "w100003", "department": "研发部",
                                    "attributes_available": False})["user"]
    assert [grant["role_name"] for grant in gov.store.list_user_roles(user["id"])] == ["viewer"]


def test_prefix_mapping_matches_sub_department(config):
    gov = Governance(config)
    gov.bootstrap(admin_password="pw")
    role = gov.create_role("dept-dev", permissions=["task.read"])
    gov.store.create_idp_group_mapping("department", "研发部/*", role["id"])
    user = gov.login_with_identity({"w3account": "w100004", "department": "研发部/Agent 平台"})["user"]
    assert [grant["role_name"] for grant in gov.store.list_user_roles(user["id"])] == ["dept-dev"]


def test_admin_roles_cannot_be_mapped_and_api_is_platform_admin_only(config, monkeypatch):
    with _client(config, monkeypatch) as client:
        gov = client.app.state.governance
        admin = _admin_headers(client)
        roles = {role["name"]: role for role in client.get("/api/v1/roles", headers=admin).json()}
        business = client.post("/api/v1/roles", headers=admin,
                               json={"name": "dept-viewer", "permissions": ["task.read"]}).json()

        denied = client.post("/api/v1/idp-mappings", headers=admin,
                             json={"claim": "department", "match": "平台部",
                                   "role_id": roles["platform_admin"]["id"]})
        assert denied.status_code == 403

        created = client.post("/api/v1/idp-mappings", headers=admin,
                              json={"claim": "department", "match": "研发部",
                                    "role_id": business["id"]})
        assert created.status_code == 201
        mapping = created.json()
        assert mapping["role_name"] == "dept-viewer"

        page = client.get("/api/v1/idp-mappings", headers=admin).json()
        assert [item["id"] for item in page["items"]] == [mapping["id"]]
        names = {role["name"] for role in page["mappable_roles"]}
        assert "dept-viewer" in names and "platform_admin" not in names

        # 域管理员不是平台管理员，不能管理映射。
        domain = next(d for d in client.get("/api/v1/domains", headers=admin).json()
                      if d["code"] == "default")
        manager = client.post("/api/v1/users", headers=admin,
                              json={"username": "mapping-manager", "password": "manager-pw"}).json()
        gov.add_membership(manager["id"], domain["id"])
        gov.grant_role(manager["id"], roles["domain_admin"]["id"], domain_id=domain["id"])
        token = client.post("/api/v1/auth/login",
                            json={"username": "mapping-manager", "password": "manager-pw"}).json()["token"]
        manager_h = {"Authorization": "Bearer " + token, "x-domain-id": domain["id"]}
        assert client.get("/api/v1/idp-mappings", headers=manager_h).status_code == 403

        assert client.delete(f"/api/v1/idp-mappings/{mapping['id']}", headers=admin).status_code == 200
        assert client.get("/api/v1/idp-mappings", headers=admin).json()["items"] == []
