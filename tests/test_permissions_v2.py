"""角色化授权 P0：角色 × 组 × 权限、个人直授、ResourceAccess 求值。

覆盖：
- 角色组内权限单独即可通过 ``service.read`` 门（旧模型里组级授权不进权限门）；
- 个人直授只对目标服务生效，不扩散到同组其他服务；
- 组覆盖只按资源类型收窄（Agent 组不影响服务）；
- ``set_role_group_permissions`` 拒绝平台类权限；
- 旧 ``user_roles.group_id`` 授权映射为组内资源权限；
- ``/me`` 暴露组权限/直授/覆盖映射，``/registry/services`` 对组内用户逐项过滤。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from agent_base.governance.registry import ServiceRegistry
from agent_base.governance.rbac import ResourceAccess
from agent_base.governance.service import Governance
from agent_base.identity import Identity


def _person(user, gov, domain_ids):
    domains = frozenset(domain_ids)
    current = next(iter(domain_ids), None)
    perms = frozenset(gov.effective_permissions(user["id"], current))
    return Identity(user["id"], user["username"], "person", False, user.get("home_domain_id"),
                    domains, current, perms, "jwt")


def _role_with_group_permissions(gov, name, group_permissions):
    role = gov.create_role(name, permissions=[])
    gov.store.set_role_group_permissions(role["id"], group_permissions)
    return role


def test_role_group_permissions_allow_service_read(config):
    gov = Governance(config)
    gov.bootstrap(admin_password="pw")
    domain = gov.list_domains()[0]
    registry = ServiceRegistry(gov.store)
    group = gov.create_group(domain["id"], "service", "G1")
    inside = registry.register(domain["id"], "S1", group_id=group["id"],
                               endpoint="https://example.invalid/1")
    outside = registry.register(domain["id"], "S2", endpoint="https://example.invalid/2")

    role = _role_with_group_permissions(gov, "ops-reader", {group["id"]: ["service.read", "tool.execute"]})
    user = gov.create_user("alice", password="pw")
    gov.add_membership(user["id"], domain["id"])
    gov.grant_role(user["id"], role["id"])

    identity = _person(user, gov, [domain["id"]])
    assert identity.permissions == frozenset()          # 没有全局权限
    assert gov.store.role_group_permission_names(user["id"]) == {
        group["id"]: {"service.read", "tool.execute"}}

    access = ResourceAccess(gov.store, identity, kind="service")
    assert access.can("service.read", gov.store.get_service(inside["id"]))
    assert not access.can("service.read", gov.store.get_service(outside["id"]))
    assert {s["name"] for s in registry.visible(identity)} == {"S1"}


def test_direct_service_permission_is_not_group_wide(config):
    gov = Governance(config)
    gov.bootstrap(admin_password="pw")
    domain = gov.list_domains()[0]
    registry = ServiceRegistry(gov.store)
    group = gov.create_group(domain["id"], "service", "G1")
    first = registry.register(domain["id"], "S1", group_id=group["id"],
                              endpoint="https://example.invalid/1")
    second = registry.register(domain["id"], "S2", group_id=group["id"],
                               endpoint="https://example.invalid/2")

    user = gov.create_user("bob", password="pw")
    gov.add_membership(user["id"], domain["id"])
    gov.store.set_user_service_permissions(user["id"], {first["id"]: ["service.read"]})

    identity = _person(user, gov, [domain["id"]])
    access = ResourceAccess(gov.store, identity, kind="service")
    assert access.can("service.read", gov.store.get_service(first["id"]))
    assert not access.can("service.read", gov.store.get_service(second["id"]))


def test_group_coverage_is_scoped_by_resource_kind(config):
    gov = Governance(config)
    gov.bootstrap(admin_password="pw")
    domain = gov.list_domains()[0]
    registry = ServiceRegistry(gov.store)
    registry.register(domain["id"], "S1", endpoint="https://example.invalid/1")
    agent_group = gov.create_group(domain["id"], "agent", "AG1")
    viewer = gov.store.get_role_by_name("viewer")

    user = gov.create_user("carol", password="pw")
    gov.add_membership(user["id"], domain["id"])
    gov.grant_role(user["id"], viewer["id"], domain_id=domain["id"])
    gov.grant_role(user["id"], viewer["id"], domain_id=domain["id"], group_id=agent_group["id"])

    assert gov.store.coverage_group_ids(user["id"], "service") == set()
    assert gov.store.coverage_group_ids(user["id"], "agent") == {agent_group["id"]}
    group_perms = gov.store.role_group_permission_names(user["id"])
    assert "service.read" not in group_perms[agent_group["id"]]
    identity = _person(user, gov, [domain["id"]])
    assert {s["name"] for s in registry.visible(identity)} == {"S1"}


def test_set_role_group_permissions_rejects_platform_permission(config):
    gov = Governance(config)
    gov.bootstrap(admin_password="pw")
    domain = gov.list_domains()[0]
    group = gov.create_group(domain["id"], "service", "G1")
    role = gov.create_role("bad", permissions=[])
    with pytest.raises(ValueError, match="不能授予 service 组"):
        gov.store.set_role_group_permissions(role["id"], {group["id"]: ["user.manage"]})


def test_legacy_group_grant_maps_to_resource_group_permissions(config):
    gov = Governance(config)
    gov.bootstrap(admin_password="pw")
    domain = gov.list_domains()[0]
    group = gov.create_group(domain["id"], "service", "G1")
    role = gov.store.get_role_by_name("domain_admin")
    user = gov.create_user("dave", password="pw")
    gov.add_membership(user["id"], domain["id"])
    gov.grant_role(user["id"], role["id"], domain_id=domain["id"], group_id=group["id"])

    names = gov.store.role_group_permission_names(user["id"])[group["id"]]
    assert "service.read" in names
    assert "tool.execute" in names
    # 平台类权限不能被组作用域放大。
    assert "user.manage" not in names


def test_me_and_service_list_for_group_scoped_user(config, monkeypatch):
    monkeypatch.setenv("AGENT_BASE_ADMIN_PASSWORD", "fixture-admin-pw")
    gov = Governance(config)
    gov.bootstrap(admin_password="fixture-admin-pw")
    domain = gov.list_domains()[0]
    registry = ServiceRegistry(gov.store)
    group = gov.create_group(domain["id"], "service", "G1")
    registry.register(domain["id"], "S1", group_id=group["id"], endpoint="https://example.invalid/1")
    outside = registry.register(domain["id"], "S2", endpoint="https://example.invalid/2")
    role = _role_with_group_permissions(gov, "ops-reader", {group["id"]: ["service.read"]})
    user = gov.create_user("erin", password="erin-pw")
    gov.add_membership(user["id"], domain["id"])
    gov.grant_role(user["id"], role["id"])

    from agent_base.web import create_app
    with TestClient(create_app(config, background=False)) as client:
        token = client.post("/api/v1/auth/login",
                            json={"username": "erin", "password": "erin-pw"}).json()["token"]
        headers = {"Authorization": "Bearer " + token}
        me = client.get("/api/v1/me", headers=headers).json()
        assert me["group_permissions"][group["id"]] == ["service.read"]
        assert me["service_permissions"] == {}
        assert me["group_coverage"]["service"] == [group["id"]]

        listed = client.get("/api/v1/registry/services", headers=headers)
        assert listed.status_code == 200
        assert {s["name"] for s in listed.json()} == {"S1"}
        assert client.get(f"/api/v1/registry/services/{outside['id']}",
                          headers=headers).status_code == 403
        assert client.get(f"/api/v1/registry/services/{outside['id']}/server-json",
                          headers=headers).status_code == 403


def test_me_aggregates_group_and_direct_permissions(config, monkeypatch):
    """前端显隐用的 per-domain 权限必须包含组内权限（含跨域组）与服务直授。"""
    monkeypatch.setenv("AGENT_BASE_ADMIN_PASSWORD", "fixture-admin-pw")
    gov = Governance(config)
    gov.bootstrap(admin_password="fixture-admin-pw")
    d1 = gov.list_domains()[0]
    d2 = gov.create_domain("team", "团队域")
    registry = ServiceRegistry(gov.store)
    local_group = gov.create_group(d1["id"], "service", "G1")
    cross_group = gov.create_group(None, "service", "跨域组")
    local_service = registry.register(d1["id"], "S1", group_id=local_group["id"],
                                      endpoint="https://example.invalid/1")
    registry.register(d1["id"], "SX", group_id=cross_group["id"], endpoint="https://example.invalid/x")

    role = _role_with_group_permissions(gov, "ops", {
        local_group["id"]: ["service.read", "tool.execute"],
        cross_group["id"]: ["service.read", "tool.execute"],
    })
    user = gov.create_user("frank", password="frank-pw")
    gov.add_membership(user["id"], d1["id"])
    gov.add_membership(user["id"], d2["id"])
    gov.grant_role(user["id"], role["id"])
    gov.store.set_user_service_permissions(user["id"], {local_service["id"]: ["service.read"]})

    from agent_base.web import create_app
    with TestClient(create_app(config, background=False)) as client:
        token = client.post("/api/v1/auth/login",
                            json={"username": "frank", "password": "frank-pw"}).json()["token"]
        me = client.get("/api/v1/me", headers={"Authorization": "Bearer " + token}).json()

    views = {domain["id"]: domain["permissions"] for domain in me["domains"]}
    # 跨域组算进所有成员域。
    assert "service.read" in views[d1["id"]]
    assert "service.read" in views[d2["id"]]
    assert "tool.execute" in views[d2["id"]]


def test_only_platform_admin_can_grant_admin_roles(config, monkeypatch):
    """普通域管理员可以分配业务角色，但不能转授管理员级角色。"""
    monkeypatch.setenv("AGENT_BASE_ADMIN_PASSWORD", "fixture-admin-pw")
    gov = Governance(config)
    gov.bootstrap(admin_password="fixture-admin-pw")
    domain = gov.list_domains()[0]
    domain_admin = gov.store.get_role_by_name("domain_admin")
    manager = gov.create_user("manager", password="manager-pw", home_domain_id=domain["id"])
    gov.add_membership(manager["id"], domain["id"])
    gov.grant_role(manager["id"], domain_admin["id"], domain_id=domain["id"])
    target = gov.create_user("target", password="target-pw")

    from agent_base.web import create_app
    with TestClient(create_app(config, background=False)) as client:
        admin_h = {"Authorization": "Bearer " + client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "fixture-admin-pw"}).json()["token"]}
        roles = {role["name"]: role for role in client.get("/api/v1/roles", headers=admin_h).json()}

        manager_token = client.post("/api/v1/auth/login",
                                    json={"username": "manager", "password": "manager-pw"}).json()["token"]
        manager_h = {"Authorization": "Bearer " + manager_token, "x-domain-id": domain["id"]}

        denied = client.post("/api/v1/grants/roles", headers=manager_h,
                             json={"user_id": target["id"], "role_id": roles["platform_admin"]["id"]})
        assert denied.status_code == 403

        allowed = client.post("/api/v1/grants/roles", headers=manager_h,
                              json={"user_id": target["id"], "role_id": roles["viewer"]["id"]})
        assert allowed.status_code == 201

        promoted = client.post("/api/v1/grants/roles", headers=admin_h,
                               json={"user_id": target["id"], "role_id": roles["platform_admin"]["id"]})
        assert promoted.status_code == 201
