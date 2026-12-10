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
    assert sorted(g["role_name"] for g in grants) == ["dept-dev", "viewer"]
    dev = next(g for g in grants if g["role_name"] == "dept-dev")
    assert dev["source"] == "idp"
    assert dev["source_ref"] == "研发部"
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
    assert sorted(g["role_name"] for g in gov.store.list_user_roles(user["id"])) == ["dept-dev", "viewer"]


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


# ---- 部门落库 / 刷新 / 映射角色区分（P5 扩展）----

def test_login_persists_department(config):
    gov = Governance(config)
    gov.bootstrap(admin_password="pw")
    user = gov.login_with_identity({"w3account": "w200001", "department": "平台部",
                                    "name": "王伟"})["user"]
    assert gov.store.get_user(user["id"])["department"] == "平台部"


def test_reapply_idp_roles_syncs_on_department_change(config):
    gov = Governance(config)
    gov.bootstrap(admin_password="pw")
    dev = gov.create_role("dept-dev", permissions=["task.read"])
    sec = gov.create_role("dept-sec", permissions=["resource.read"])
    gov.store.create_idp_group_mapping("department", "研发部", dev["id"])
    gov.store.create_idp_group_mapping("department", "安全部", sec["id"])
    user = gov.login_with_identity({"w3account": "w200002", "department": "研发部"})["user"]
    assert sorted(g["role_name"] for g in gov.store.list_user_roles(user["id"])) == ["dept-dev", "viewer"]
    # 登录不会重算映射；管理员刷新部门/映射时 reapply_idp_roles 才撤销 dept-dev、授予 dept-sec
    gov.reapply_idp_roles(user["id"], "安全部")
    assert sorted(g["role_name"] for g in gov.store.list_user_roles(user["id"])) == ["dept-sec", "viewer"]


def test_refresh_user_department_with_mock_directory(config):
    from agent_base.sso import MockDirectory

    gov = Governance(config)
    gov.bootstrap(admin_password="pw")
    role = gov.create_role("dept-dev", permissions=["task.read"])
    gov.store.create_idp_group_mapping("department", "平台部", role["id"])
    user = gov.login_with_identity({"w3account": "t00123123", "department": "", "name": ""})["user"]
    # 空部门 → 系统默认 viewer
    assert [g["role_name"] for g in gov.store.list_user_roles(user["id"])] == ["viewer"]

    result = gov.refresh_user_department(user["id"], MockDirectory())
    assert result["department"] == "平台部"
    assert sorted(g["role_name"] for g in gov.store.list_user_roles(user["id"])) == ["dept-dev", "viewer"]


def test_reapply_department_mapping_refreshes_existing_users(config):
    gov = Governance(config)
    gov.bootstrap(admin_password="pw")
    role = gov.create_role("dept-dev", permissions=["task.read"])
    u1 = gov.login_with_identity({"w3account": "w200003", "department": "研发部"})["user"]
    u2 = gov.login_with_identity({"w3account": "w200004", "department": "研发部"})["user"]
    # 成员已存在后才加映射 → 立即刷新该部门成员
    gov.store.create_idp_group_mapping("department", "研发部", role["id"])
    count = gov.reapply_department_mapping("研发部")
    assert count == 2
    for uid in (u1["id"], u2["id"]):
        assert sorted(g["role_name"] for g in gov.store.list_user_roles(uid)) == ["dept-dev", "viewer"]


def test_set_user_roles_preserves_idp_roles(config):
    gov = Governance(config)
    gov.bootstrap(admin_password="pw")
    dev = gov.create_role("dept-dev", permissions=["task.read"])
    manual = gov.create_role("manual-role", permissions=["resource.read"])
    gov.store.create_idp_group_mapping("department", "研发部", dev["id"])
    user = gov.login_with_identity({"w3account": "w200005", "department": "研发部"})["user"]
    # 手工整集合写入只含 manual-role → 映射的 dept-dev 与基线 viewer 都不被停用
    gov.store.set_user_roles(user["id"], [manual["id"]])
    names = {g["role_name"] for g in gov.store.list_user_roles(user["id"])}
    assert names == {"viewer", "dept-dev", "manual-role"}


def test_web_refresh_department_and_known_departments(config, monkeypatch):
    from agent_base.sso import MockDirectory
    import agent_base.sso.directory as directory_mod

    with _client(config, monkeypatch) as client:
        gov = client.app.state.governance
        gov.bootstrap(admin_password="fixture-admin-pw")
        admin = _admin_headers(client)
        role = client.post("/api/v1/roles", headers=admin,
                           json={"name": "dept-dev", "permissions": ["task.read"]}).json()
        client.post("/api/v1/idp-mappings", headers=admin,
                    json={"claim": "department", "match": "平台部", "role_id": role["id"]})
        gov.login_with_identity({"w3account": "t00123123", "department": "", "name": ""})
        user = gov.store.get_user_by_w3account("t00123123")

        # 让刷新走带演示数据的 mock 目录
        monkeypatch.setattr(directory_mod, "select_directory", lambda cfg: MockDirectory())
        resp = client.post(f"/api/v1/users/{user['id']}/refresh-department", headers=admin)
        assert resp.status_code == 200
        assert resp.json()["department"] == "平台部"
        assert sorted(g["role_name"] for g in gov.store.list_user_roles(user["id"])) == ["dept-dev", "viewer"]

        page = client.get("/api/v1/idp-mappings", headers=admin).json()
        assert [d["name"] for d in page["known_departments"]] == ["平台部"]


def test_refresh_all_departments_with_mock_directory(config):
    from agent_base.sso import MockDirectory

    gov = Governance(config)
    gov.bootstrap(admin_password="pw")
    role = gov.create_role("dept-dev", permissions=["task.read"])
    gov.store.create_idp_group_mapping("department", "平台部", role["id"])
    gov.login_with_identity({"w3account": "t00123123", "department": "", "name": ""})
    gov.login_with_identity({"w3account": "t99999999", "department": "", "name": ""})

    result = gov.refresh_all_departments(MockDirectory())
    assert result["updated"] == 2
    hit = gov.store.get_user_by_w3account("t00123123")
    miss = gov.store.get_user_by_w3account("t99999999")
    assert hit["department"] == "平台部"
    assert sorted(g["role_name"] for g in gov.store.list_user_roles(hit["id"])) == ["dept-dev", "viewer"]
    assert miss["department"] == ""   # 目录查不到，保持空、仅 viewer


def test_refresh_keeps_existing_department_when_directory_misses(config):
    from agent_base.sso import MockDirectory

    gov = Governance(config)
    gov.bootstrap(admin_password="pw")
    user = gov.login_with_identity({"w3account": "t99999999", "department": "平台部",
                                    "name": "王伟"})["user"]
    # 目录（空 mock）查不到 → 保留原部门，不清空
    result = gov.refresh_user_department(user["id"], MockDirectory({}))
    assert result["department"] == "平台部"
    assert gov.store.get_user(user["id"])["department"] == "平台部"


def test_web_refresh_all_departments(config, monkeypatch):
    from agent_base.sso import MockDirectory
    import agent_base.sso.directory as directory_mod

    with _client(config, monkeypatch) as client:
        gov = client.app.state.governance
        gov.bootstrap(admin_password="fixture-admin-pw")
        admin = _admin_headers(client)
        role = client.post("/api/v1/roles", headers=admin,
                           json={"name": "dept-dev", "permissions": ["task.read"]}).json()
        client.post("/api/v1/idp-mappings", headers=admin,
                    json={"claim": "department", "match": "平台部", "role_id": role["id"]})
        gov.login_with_identity({"w3account": "t00123123", "department": "", "name": ""})

        monkeypatch.setattr(directory_mod, "select_directory", lambda cfg: MockDirectory())
        resp = client.post("/api/v1/users/refresh-departments", headers=admin)
        assert resp.status_code == 200
        assert resp.json()["updated"] == 1
        user = gov.store.get_user_by_w3account("t00123123")
        assert user["department"] == "平台部"
        assert sorted(g["role_name"] for g in gov.store.list_user_roles(user["id"])) == ["dept-dev", "viewer"]
