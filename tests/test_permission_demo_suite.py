"""权限治理演示套件：角色矩阵、服务分组、成员授权、直授例外与 SSO。

这套测试描述的是「对外演示」时的完整路径，而不是零散单元断言：

1. 目录：22 个权限、6 个内置角色；
2. 建人：人员 / 服务账号，归属域、角色、域成员；
3. 建服务：注册、改名、换分组、多组、删除；
4. 改角色：权限整集合替换、组开关展开、乐观锁、立即生效；
5. 改授权：成员换角色、服务可见范围随组收窄/放宽；
6. 直授例外：角色已覆盖的格子锁定，只有未覆盖服务可直授；
7. 边界：域管理员不能转授管理员角色、不能改自己、平台管理员受保护；
8. SSO：部门映射只在首次建号生效，未命中回落 viewer；
9. 审计：所有写操作留痕；
10. 服务账号：API key 登录但不可浏览服务目录。

演示数据由 ``scripts/permission_demo_data.py`` 创建，和
``scripts/seed_permission_demo.py`` 使用同一份定义，文档中的账号/服务表与
这里实际断言的对象一致。
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from permission_demo_data import (  # noqa: E402
    DEMO_USER_PASSWORD,
    ensure_demo,
)
from agent_base.governance.store import BUILTIN_PERMISSIONS  # noqa: E402

ADMIN_PASSWORD = "fixture-admin-pw"


@pytest.fixture
def demo(config, monkeypatch):
    monkeypatch.setenv("AGENT_BASE_ADMIN_PASSWORD", ADMIN_PASSWORD)
    from agent_base.web import create_app
    app = create_app(config, background=False)
    gov = app.state.governance
    summary = ensure_demo(gov)
    with TestClient(app) as client:
        yield {"client": client, "gov": gov, "summary": summary}


def _login(client, username, password=DEMO_USER_PASSWORD, domain_id=None):
    response = client.post("/api/v1/auth/login",
                           json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    headers = {"Authorization": "Bearer " + response.json()["token"]}
    if domain_id:
        headers["x-domain-id"] = domain_id
    return headers


def _admin(client):
    return _login(client, "admin", ADMIN_PASSWORD)


def _by_name(items, name):
    return next(item for item in items if item["name"] == name)


def _user_id(summary, username):
    return next(item["id"] for item in summary["users"] if item["username"] == username)


def _visible(client, headers):
    response = client.get("/api/v1/registry/services", headers=headers)
    assert response.status_code == 200, response.text
    return {service["name"] for service in response.json()}


def _domain_id(summary, code):
    return next(item["id"] for item in summary["domains"] if item["code"] == code)


def _group_id(summary, name):
    return next(item["id"] for item in summary["groups"] if item["name"] == name)


def _role_id(client, admin, name):
    return _by_name(client.get("/api/v1/roles", headers=admin).json(), name)["id"]


# ---------------------------------------------------------------------------
# 1. 权限目录与内置角色
# ---------------------------------------------------------------------------

def test_permission_catalog_and_builtin_roles(demo):
    """权限目录固定为 24 项（含知识库 write/admin）；内置角色只读，自定义角色带组开关。"""
    client, admin = demo["client"], _admin(demo["client"])

    permissions = client.get("/api/v1/permissions", headers=admin).json()
    assert {item["name"] for item in permissions} == set(BUILTIN_PERMISSIONS)
    assert len(permissions) == 24

    roles = client.get("/api/v1/roles", headers=admin).json()
    builtin = {role["name"] for role in roles if role["is_builtin"]}
    assert builtin == {"platform_admin", "auditor", "domain_admin",
                       "developer", "viewer", "service_runner"}
    platform = _by_name(roles, "platform_admin")
    assert set(platform["permissions"]) == set(BUILTIN_PERMISSIONS)
    viewer = _by_name(roles, "viewer")
    assert "service.read" in viewer["permissions"]
    assert "service.write" not in viewer["permissions"]

    operator = _by_name(roles, "支付运营")
    pay_group = _group_id(demo["summary"], "支付服务组")
    assert [(item["group_id"], item["kind"]) for item in operator["group_permissions"]] == \
        [(pay_group, "service")]
    assert set(operator["group_permissions"][0]["permissions"]) == {"service.read", "tool.execute"}

    headers = _login(client, "zhangwei")
    me = client.get("/api/v1/me", headers=headers).json()
    assert me["group_coverage"]["service"] == [pay_group]
    assert me["group_permissions"][pay_group] == ["service.read", "tool.execute"]
    domain_view = next(d for d in me["domains"] if d["code"] == "default")
    assert {"service.read", "tool.execute", "task.write"} <= set(domain_view["permissions"])


# ---------------------------------------------------------------------------
# 2. 演示世界与可见性矩阵
# ---------------------------------------------------------------------------

def test_demo_users_services_and_visibility_matrix(demo):
    """6 个演示账号 / 8 个服务；每个角色的可见服务与文档矩阵一致。"""
    client, admin = demo["client"], _admin(demo["client"])
    summary = demo["summary"]

    page = client.get("/api/v1/users?limit=100", headers=admin).json()
    assert page["total"] == 7  # admin + 6 个演示账号
    names = {item["username"] for item in page["items"]}
    assert {"zhangwei", "liuyang", "wangfang", "chenjing", "zhaolei",
            "svc-ticket-bot"} <= names

    services = client.get("/api/v1/registry/services", headers=admin).json()
    assert {service["name"] for service in services} == {
        "pay-gateway", "refund-center", "risk-scan", "notify-hub",
        "shared-vault", "legacy-billing", "report-sql", "report-export"}

    expected = summary["visibility"]
    assert expected["zhangwei"] == ["pay-gateway", "refund-center", "risk-scan"]
    assert expected["liuyang"] == ["report-export", "report-sql", "shared-vault"]
    assert expected["wangfang"] == ["notify-hub", "pay-gateway", "refund-center", "risk-scan"]
    assert len(expected["chenjing"]) == 6
    assert len(expected["zhaolei"]) == 6
    assert expected["svc-ticket-bot"] == []

    for username in ("zhangwei", "liuyang", "wangfang", "chenjing", "zhaolei"):
        headers = _login(client, username,
                         domain_id=_domain_id(summary, "data-platform")
                         if username == "liuyang" else _domain_id(summary, "default"))
        assert _visible(client, headers) == set(expected[username]), username

    # 平台管理员不受分组收窄：两个域全部可见。
    assert len(_visible(client, admin)) == 8


def test_me_aggregates_group_permissions_and_direct_grants(demo):
    """前端显隐依赖 /me 的组权限、直授、覆盖集合与逐域聚合。"""
    client = demo["client"]
    pay_group = _group_id(demo["summary"], "支付服务组")
    ticket_group = _group_id(demo["summary"], "工单服务组")
    notify = _by_name(demo["summary"]["services"], "notify-hub")

    me = client.get("/api/v1/me", headers=_login(client, "wangfang")).json()
    assert me["group_permissions"][pay_group] == ["service.read", "tool.execute"]
    assert me["service_permissions"][notify["id"]] == ["service.read", "tool.execute"]
    assert set(me["group_coverage"]["service"]) == {pay_group, ticket_group}
    view = next(d for d in me["domains"] if d["code"] == "default")
    assert {"service.read", "tool.execute", "task.read"} <= set(view["permissions"])


# ---------------------------------------------------------------------------
# 3. 创建与修改用户
# ---------------------------------------------------------------------------

def test_create_and_modify_user_via_http(demo):
    """人员账号：建号 → 改显示名 → 换角色 → 加域 → 停用/启用。"""
    client, admin = demo["client"], _admin(demo["client"])
    default = _domain_id(demo["summary"], "default")
    data = _domain_id(demo["summary"], "data-platform")
    viewer = _role_id(client, admin, "viewer")

    created = client.post("/api/v1/users", headers=admin, json={
        "username": "demo-new", "password": "new-pass-2026",
        "display_name": "新成员", "home_domain_id": default,
    })
    assert created.status_code == 201, created.text
    user_id = created.json()["id"]

    patched = client.patch(f"/api/v1/users/{user_id}", headers=admin,
                           json={"display_name": "新成员（已改名）"})
    assert patched.status_code == 200
    assert patched.json()["display_name"] == "新成员（已改名）"

    granted = client.put(f"/api/v1/users/{user_id}/roles", headers=admin,
                         json={"role_ids": [viewer]})
    assert granted.status_code == 200
    assert granted.json()["role_ids"] == [viewer]

    domains = client.put(f"/api/v1/users/{user_id}/domains", headers=admin,
                         json={"domain_ids": [default, data]})
    assert domains.status_code == 200
    assert set(domains.json()["domain_ids"]) == {default, data}

    found = client.get("/api/v1/users?q=demo-new", headers=admin).json()
    assert found["total"] == 1
    row = found["items"][0]
    assert [role["name"] for role in row["roles"]] == ["viewer"]
    assert set(row["domain_ids"]) == {default, data}

    # 新账号登录后立即拿到 viewer 的 service.read。
    member = _login(client, "demo-new", "new-pass-2026")
    assert "service.read" in client.get("/api/v1/me", headers=member).json()["effective_permissions"]

    assert client.patch(f"/api/v1/users/{user_id}", headers=admin,
                        json={"status": "disabled"}).status_code == 200
    assert client.post("/api/v1/auth/login",
                       json={"username": "demo-new", "password": "new-pass-2026"}).status_code == 401
    assert client.patch(f"/api/v1/users/{user_id}", headers=admin,
                        json={"status": "active"}).status_code == 200


# ---------------------------------------------------------------------------
# 4. 创建与修改服务
# ---------------------------------------------------------------------------

def test_create_and_modify_service_via_http(demo):
    """服务：注册 → 改名/改说明 → 换分组 → 可见性变化 → 删除。"""
    client, admin = demo["client"], _admin(demo["client"])
    default = _domain_id(demo["summary"], "default")
    pay = _group_id(demo["summary"], "支付服务组")
    cross = _group_id(demo["summary"], "跨域共享组")

    created = client.post("/api/v1/registry/services", headers=admin, json={
        "domain_id": default, "name": "audit-trail", "transport": "remote",
        "endpoint": "https://audit-trail.example.invalid/mcp",
        "group_ids": [pay], "description": "操作审计留痕（演示）",
    })
    assert created.status_code == 201, created.text
    service = created.json()
    assert set(service["group_ids"]) == {pay}

    # 修改名称/说明/分组：改名后旧名字不可再用，新名字进入支付组。
    updated = client.patch(f"/api/v1/registry/services/{service['id']}", headers=admin, json={
        "name": "audit-trail-v2", "description": "审计留痕 v2",
        "group_ids": [cross],
    })
    assert updated.status_code == 200, updated.text
    assert updated.json()["name"] == "audit-trail-v2"
    assert set(updated.json()["group_ids"]) == {cross}

    zhangwei = _login(client, "zhangwei", domain_id=default)
    liuyang = _login(client, "liuyang", domain_id=_domain_id(demo["summary"], "data-platform"))
    assert "audit-trail-v2" not in _visible(client, zhangwei)
    assert "audit-trail-v2" in _visible(client, liuyang)  # 跨域组对数据平台成员可见

    # 换回支付组：可见性立即反转。
    assert client.patch(f"/api/v1/registry/services/{service['id']}", headers=admin,
                        json={"group_ids": [pay]}).status_code == 200
    assert "audit-trail-v2" in _visible(client, zhangwei)
    assert "audit-trail-v2" not in _visible(client, liuyang)

    # 非法 endpoint 被拒绝；删除后不可再读。
    assert client.patch(f"/api/v1/registry/services/{service['id']}", headers=admin,
                        json={"endpoint": "ftp://bad"}).status_code == 400
    assert client.delete(f"/api/v1/registry/services/{service['id']}",
                         headers=admin).status_code == 200
    assert client.get(f"/api/v1/registry/services/{service['id']}",
                      headers=admin).status_code == 404


# ---------------------------------------------------------------------------
# 5. 修改角色矩阵
# ---------------------------------------------------------------------------

def test_modify_role_permissions_and_effect_is_immediate(demo):
    """角色权限整集合替换 + 组开关变更，用户下一次请求即生效。"""
    client, admin = demo["client"], _admin(demo["client"])
    default = _domain_id(demo["summary"], "default")
    pay = _group_id(demo["summary"], "支付服务组")
    cross = _group_id(demo["summary"], "跨域共享组")
    role = _by_name(client.get("/api/v1/roles", headers=admin).json(), "支付运营")
    zhangwei = _login(client, "zhangwei", domain_id=default)

    patched = client.patch(f"/api/v1/roles/{role['id']}", headers=admin, json={
        "permissions": ["task.read"], "group_ids": [pay],
        "expected": {"permissions": sorted(role["permissions"]), "group_ids": [pay]},
    })
    assert patched.status_code == 200, patched.text
    assert sorted(patched.json()["permissions"]) == ["task.read"]

    me = client.get("/api/v1/me", headers=zhangwei).json()
    view = next(d for d in me["domains"] if d["id"] == default)
    assert "task.read" in view["permissions"]
    assert "task.write" not in view["permissions"]
    assert "service.read" in view["permissions"]  # 组开关仍然生效

    # 追加跨域共享组：张伟立刻能看到 shared-vault。
    assert client.patch(f"/api/v1/roles/{role['id']}", headers=admin, json={
        "permissions": ["task.read"], "group_ids": [pay, cross]}).status_code == 200
    assert "shared-vault" in _visible(client, zhangwei)

    # 乐观锁：expected 过期返回 409，不会覆盖别人刚保存的矩阵。
    stale = client.patch(f"/api/v1/roles/{role['id']}", headers=admin, json={
        "permissions": [], "expected": {"permissions": ["task.read"], "group_ids": [pay]}})
    assert stale.status_code == 409

    # 恢复演示状态。
    assert client.patch(f"/api/v1/roles/{role['id']}", headers=admin, json={
        "permissions": sorted(role["permissions"]), "group_ids": [pay]}).status_code == 200


# ---------------------------------------------------------------------------
# 6. 直授例外（用户 × 服务）
# ---------------------------------------------------------------------------

def test_direct_service_exception_locked_and_unlocked(demo):
    """角色覆盖的格子锁定；未覆盖服务可直授，清空后立即收回。"""
    client, admin = demo["client"], _admin(demo["client"])
    notify = _by_name(demo["summary"]["services"], "notify-hub")
    pay = _by_name(demo["summary"]["services"], "pay-gateway")
    wangfang = _login(client, "wangfang")

    page = client.get("/api/v1/service-access?limit=100", headers=admin).json()
    row = next(item for item in page["items"] if item["user"]["username"] == "wangfang")
    states = {state["service_id"]: state for state in row["states"]}
    assert states[pay["id"]]["locked"] is True and states[pay["id"]]["allowed"] is True
    assert states[notify["id"]]["locked"] is False and states[notify["id"]]["allowed"] is True
    assert states[notify["id"]]["direct"] == ["service.read", "tool.execute"]

    # 继承格不能直授。
    blocked = client.put(f"/api/v1/users/{row['user']['id']}/service-permissions",
                         headers=admin, json={"service_ids": [pay["id"]]})
    assert blocked.status_code == 409
    assert "角色" in blocked.json()["detail"]

    # 清空直授：通知中心从可见列表消失。
    cleared = client.put(f"/api/v1/users/{row['user']['id']}/service-permissions",
                         headers=admin, json={"service_ids": [], "expected": [notify["id"]]})
    assert cleared.status_code == 200
    assert "notify-hub" not in _visible(client, wangfang)
    assert client.get("/api/v1/me", headers=wangfang).json()["service_permissions"] == {}

    # 重新直授：立即恢复。
    restored = client.put(f"/api/v1/users/{row['user']['id']}/service-permissions",
                          headers=admin, json={"service_ids": [notify["id"]], "expected": []})
    assert restored.status_code == 200
    assert "notify-hub" in _visible(client, wangfang)

    stale = client.put(f"/api/v1/users/{row['user']['id']}/service-permissions",
                       headers=admin, json={"service_ids": [], "expected": []})
    assert stale.status_code == 409

    # 域管理员：本域服务已由域内角色覆盖，直授页应显示锁；数据平台域的服务不误锁。
    manager = next(item for item in page["items"] if item["user"]["username"] == "zhaolei")
    manager_states = {state["service_id"]: state for state in manager["states"]}
    default_services = [service for service in demo["summary"]["services"]
                        if service["domain"] == "default"]
    data_services = [service for service in demo["summary"]["services"]
                     if service["domain"] == "data-platform"]
    assert all(manager_states[service["id"]]["locked"] for service in default_services)
    assert not any(manager_states[service["id"]]["locked"] for service in data_services)


# ---------------------------------------------------------------------------
# 7. 成员换角色 → 服务范围变化
# ---------------------------------------------------------------------------

def test_member_role_switch_changes_service_scope(demo):
    """把张伟从「支付运营」换成「报表分析师」，可见服务随之切换。"""
    client, admin = demo["client"], _admin(demo["client"])
    default = _domain_id(demo["summary"], "default")
    zhangwei_id = _user_id(demo["summary"], "zhangwei")
    payment = _role_id(client, admin, "支付运营")
    analyst = _role_id(client, admin, "报表分析师")

    assert client.put(f"/api/v1/users/{zhangwei_id}/roles", headers=admin,
                      json={"role_ids": [analyst]}).status_code == 200
    switched = _login(client, "zhangwei", domain_id=default)
    assert _visible(client, switched) == {"report-export", "report-sql", "shared-vault"}

    # 角色全部撤销：没有 service.read，目录为空（不会回落到全域）。
    assert client.put(f"/api/v1/users/{zhangwei_id}/roles", headers=admin,
                      json={"role_ids": []}).status_code == 200
    assert _visible(client, _login(client, "zhangwei", domain_id=default)) == set()

    # 恢复。
    assert client.put(f"/api/v1/users/{zhangwei_id}/roles", headers=admin,
                      json={"role_ids": [payment]}).status_code == 200


# ---------------------------------------------------------------------------
# 8. 新建角色、校验与删除保护
# ---------------------------------------------------------------------------

def test_create_role_validation_and_delete_protection(demo):
    """组开关展开、非法权限拒绝、角色被引用时不可删除。"""
    client, admin = demo["client"], _admin(demo["client"])
    report_group = _group_id(demo["summary"], "报表服务组")
    default = _domain_id(demo["summary"], "default")

    created = client.post("/api/v1/roles", headers=admin, json={
        "name": "值班只读", "description": "值班同学：任务只读 + 报表组",
        "permissions": ["task.read"], "group_ids": [report_group],
    })
    assert created.status_code == 201, created.text
    role = created.json()
    assert role["group_ids"] == [report_group]
    listed = _by_name(client.get("/api/v1/roles", headers=admin).json(), "值班只读")
    assert [(item["group_id"], set(item["permissions"])) for item in listed["group_permissions"]] == \
        [(report_group, {"service.read", "tool.execute"})]

    bad = client.patch(f"/api/v1/roles/{role['id']}", headers=admin,
                       json={"permissions": ["not.a.permission"]})
    assert bad.status_code == 400
    assert "未知权限" in bad.json()["detail"]

    assert client.patch(f"/api/v1/roles/{role['id']}", headers=admin,
                        json={"permissions": ["task.read"], "group_ids": []}).status_code == 200

    user = client.post("/api/v1/users", headers=admin, json={
        "username": "oncall", "password": "oncall-pw", "home_domain_id": default}).json()
    grant = client.post("/api/v1/grants/roles", headers=admin,
                        json={"user_id": user["id"], "role_id": role["id"]})
    assert grant.status_code == 201
    blocked = client.delete(f"/api/v1/roles/{role['id']}", headers=admin)
    assert blocked.status_code == 409
    assert "不能删除" in blocked.json()["detail"]

    assert client.delete(f"/api/v1/grants/roles/{grant.json()['id']}",
                         headers=admin).status_code == 200
    assert client.delete(f"/api/v1/roles/{role['id']}", headers=admin).status_code == 200


# ---------------------------------------------------------------------------
# 9. 管理员边界
# ---------------------------------------------------------------------------

def test_admin_boundary_and_self_edit_guards(demo):
    """域管理员能管本域成员，但不能转授管理员角色/修改自己/碰 SSO 映射。"""
    client, admin = demo["client"], _admin(demo["client"])
    default = _domain_id(demo["summary"], "default")
    manager = _login(client, "zhaolei", domain_id=default)
    target = client.post("/api/v1/users", headers=admin, json={
        "username": "promote-me", "password": "target-pw", "home_domain_id": default}).json()
    admin_user = next(item for item in client.get("/api/v1/users?q=admin", headers=admin).json()["items"]
                      if item["username"] == "admin")
    platform = _role_id(client, admin, "platform_admin")
    viewer = _role_id(client, admin, "viewer")

    assert client.get("/api/v1/users", headers=manager).status_code == 200

    denied = client.post("/api/v1/grants/roles", headers=manager,
                         json={"user_id": target["id"], "role_id": platform})
    assert denied.status_code == 403

    assert client.put(f"/api/v1/users/{admin_user['id']}/roles", headers=admin,
                      json={"role_ids": [viewer]}).status_code == 403
    manager_id = _user_id(demo["summary"], "zhaolei")
    assert client.put(f"/api/v1/users/{manager_id}/roles", headers=manager,
                      json={"role_ids": [viewer]}).status_code == 403

    # 非平台管理员不能创建含 *.manage 的角色，也不能访问 SSO 映射。
    assert client.post("/api/v1/roles", headers=manager, json={
        "name": "越权管理员", "permissions": ["user.manage"]}).status_code == 403
    assert client.get("/api/v1/idp-mappings", headers=manager).status_code == 403

    # 普通业务角色可以创建和删除。
    business = client.post("/api/v1/roles", headers=manager, json={
        "name": "域内业务角色", "permissions": ["task.read"]})
    assert business.status_code == 201
    assert client.delete(f"/api/v1/roles/{business.json()['id']}",
                         headers=manager).status_code == 200


# ---------------------------------------------------------------------------
# 10. SSO 部门映射
# ---------------------------------------------------------------------------

def test_sso_department_mapping_first_login_only(demo):
    """部门映射在首次建号生效；基线 viewer 始终保留；未命中仅回落 viewer；管理员角色不可映射。"""
    client, admin = demo["client"], _admin(demo["client"])
    gov = demo["gov"]

    session = gov.login_with_identity(
        {"w3account": "w3-9001", "name": "孙悦", "department": "支付部"})
    provisioned = gov.store.get_user(session["user"]["id"])
    roles = [item["role_name"] for item in gov.store.list_user_roles(provisioned["id"])]
    assert sorted(roles) == ["viewer", "支付运营"]
    assert provisioned["display_name"] == "孙悦"

    fallback = gov.login_with_identity(
        {"w3account": "w3-9002", "name": "周舟", "department": "神秘部门"})
    fallback_user = gov.store.get_user(fallback["user"]["id"])
    assert [item["role_name"] for item in gov.store.list_user_roles(fallback_user["id"])] == ["viewer"]

    mappings = client.get("/api/v1/idp-mappings", headers=admin).json()
    assert {(item["match"], item["role_name"]) for item in mappings["items"]} == {
        ("支付部", "支付运营"), ("数据平台部", "报表分析师")}
    assert any(item["department"] == "神秘部门"
               for item in mappings["unmatched_departments"])

    platform = _role_id(client, admin, "platform_admin")
    denied = client.post("/api/v1/idp-mappings", headers=admin,
                         json={"claim": "department", "match": "管理层", "role_id": platform})
    assert denied.status_code == 403

    # 二次登录幂等：viewer + 映射角色各一条，不重复授权。
    gov.login_with_identity({"w3account": "w3-9001", "name": "孙悦", "department": "支付部"})
    assert len(gov.store.list_user_roles(provisioned["id"])) == 2


# ---------------------------------------------------------------------------
# 11. 审计
# ---------------------------------------------------------------------------

def test_audit_trail_covers_all_writes(demo):
    """建号、建角色、建组、注册服务、改授权都进入审计，普通成员不可读。"""
    client, admin = demo["client"], _admin(demo["client"])
    audit = client.get("/api/v1/audit?limit=500", headers=admin).json()
    actions = {item["action"] for item in audit}
    assert {"service.register", "role.create", "group.create", "user.create",
            "user.roles_set", "user.service_permissions_set",
            "auth.bootstrap"} <= actions
    assert all(isinstance(item["detail"], dict) for item in audit)

    # 域成员变更也会留痕。
    default = _domain_id(demo["summary"], "default")
    data = _domain_id(demo["summary"], "data-platform")
    client.put(f"/api/v1/users/{_user_id(demo['summary'], 'zhangwei')}/domains",
               headers=admin, json={"domain_ids": [default, data]})
    actions = {item["action"] for item in
               client.get("/api/v1/audit?limit=500", headers=admin).json()}
    assert "user.domains_set" in actions
    assert client.get("/api/v1/audit", headers=_login(client, "zhangwei")).status_code == 403


# ---------------------------------------------------------------------------
# 12. 服务账号
# ---------------------------------------------------------------------------

def test_service_account_api_key_and_directory_boundary(demo):
    """服务账号用 API key 登录，有 service.read 也不能浏览服务目录。"""
    client, admin = demo["client"], _admin(demo["client"])
    default = _domain_id(demo["summary"], "default")
    runner = _role_id(client, admin, "service_runner")

    created = client.post("/api/v1/users", headers=admin, json={
        "username": "svc-demo-api", "user_type": "service", "home_domain_id": default})
    assert created.status_code == 201
    api_key = created.json()["api_key"]

    session = client.post("/api/v1/auth/api-key", json={"key": api_key})
    assert session.status_code == 200
    headers = {"Authorization": "Bearer " + session.json()["token"]}

    assert client.put(f"/api/v1/users/{created.json()['id']}/roles", headers=admin,
                      json={"role_ids": [runner]}).status_code == 200
    me = client.get("/api/v1/me", headers=headers).json()
    assert "service.read" in me["effective_permissions"]
    assert client.get("/api/v1/registry/services", headers=headers).json() == []
    assert client.post("/api/v1/auth/api-key", json={"key": "bogus"}).status_code == 401


# ---------------------------------------------------------------------------
# 13. 一个服务属于多个组
# ---------------------------------------------------------------------------

def test_service_multi_group_membership(demo):
    """服务可以同时属于多个组；跨域组会让另一个域的角色也看到它。"""
    client, admin = demo["client"], _admin(demo["client"])
    data = _domain_id(demo["summary"], "data-platform")
    default = _domain_id(demo["summary"], "default")
    pay = _group_id(demo["summary"], "支付服务组")
    cross = _group_id(demo["summary"], "跨域共享组")
    pay_service = _by_name(demo["summary"]["services"], "pay-gateway")

    updated = client.patch(f"/api/v1/registry/services/{pay_service['id']}", headers=admin,
                           json={"group_ids": [pay, cross]})
    assert updated.status_code == 200
    assert set(updated.json()["group_ids"]) == {pay, cross}

    groups = {group["id"]: group for group in client.get("/api/v1/groups", headers=admin).json()}
    assert groups[cross]["member_count"] == 2  # shared-vault + pay-gateway

    liuyang = _login(client, "liuyang", domain_id=data)
    assert "pay-gateway" in _visible(client, liuyang)
    zhangwei = _login(client, "zhangwei", domain_id=default)
    assert "pay-gateway" in _visible(client, zhangwei)

    # 移除跨域组：数据平台分析师立即失去该服务。
    assert client.patch(f"/api/v1/registry/services/{pay_service['id']}", headers=admin,
                        json={"group_ids": [pay]}).status_code == 200
    assert "pay-gateway" not in _visible(client, _login(client, "liuyang", domain_id=data))


# ---------------------------------------------------------------------------
# 14. Agent 组开关与服务隔离
# ---------------------------------------------------------------------------

def test_agent_group_switch_is_isolated_from_services(demo):
    """Agent 组只展开 agent.*，不会被当成服务组收窄服务可见性。"""
    client, admin = demo["client"], _admin(demo["client"])
    agent_group = _group_id(demo["summary"], "智能助手组")
    payment = _role_id(client, admin, "支付运营")
    zhangwei = _user_id(demo["summary"], "zhangwei")

    created = client.post("/api/v1/roles", headers=admin, json={
        "name": "智能助手使用", "permissions": ["task.read"],
        "group_ids": [agent_group],
    })
    assert created.status_code == 201, created.text
    role = _by_name(client.get("/api/v1/roles", headers=admin).json(), "智能助手使用")
    assert [(item["group_id"], set(item["permissions"])) for item in role["group_permissions"]] == \
        [(agent_group, {"agent.read", "agent.run"})]

    assert client.put(f"/api/v1/users/{zhangwei}/roles", headers=admin, json={
        "role_ids": [payment, role["id"]]}).status_code == 200
    me = client.get("/api/v1/me", headers=_login(client, "zhangwei")).json()
    assert me["group_permissions"][agent_group] == ["agent.read", "agent.run"]
    assert me["group_coverage"]["service"] == [_group_id(demo["summary"], "支付服务组")]
    assert me["group_coverage"]["agent"] == [agent_group]
    # Agent 组不参与服务收窄，支付三件套保持不变。
    assert _visible(client, _login(client, "zhangwei")) == {
        "pay-gateway", "refund-center", "risk-scan"}

    # 恢复。
    client.put(f"/api/v1/users/{zhangwei}/roles", headers=admin,
               json={"role_ids": [payment]})
    client.delete(f"/api/v1/roles/{role['id']}", headers=admin)
