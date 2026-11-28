"""服务 / Gateway 注册与 D1 可见性收窄（AIHO-26）。

覆盖集中可见性解析层 ``service_visible`` / ``ServiceRegistry.visible`` 的：
- 未授服务分组 → 回落可域内全集；
- 被授服务分组 → 收窄到授予分组并集（跨域分组成员一并可见）；
- 受信任身份旁路、service 账号不可见；
- gateway.call 的服务可见性强制；
- 跨域分组注册校验；
- HTTP 端点的域级过滤、非管理员 403、按「权限域 + 群组」收窄。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from agent_base.governance.gateway import Gateway
from agent_base.governance.registry import ServiceRegistry, service_visible
from agent_base.governance.service import Governance
from agent_base.identity import Identity


def _person(user, gov, domain_ids):
    """按用户构造一个 person 类型 Identity（可见性判定只关心 user_id 与 domains）。"""
    domains = frozenset(domain_ids)
    current = next(iter(domain_ids), None)
    perms = frozenset(gov.effective_permissions(user["id"], current))
    return Identity(user["id"], user["username"], "person", False, user.get("home_domain_id"),
                    domains, current, perms, "jwt")


def test_service_visible_fallback_and_group_narrowing(config):
    gov = Governance(config)
    gov.bootstrap(admin_password="pw")
    domain = gov.list_domains()[0]
    registry = ServiceRegistry(gov.store)
    g1 = gov.create_group(domain["id"], "service", "G1")
    g2 = gov.create_group(domain["id"], "service", "G2")
    registry.register(domain["id"], "S1", group_id=g1["id"], endpoint="https://example.invalid/1")
    registry.register(domain["id"], "S2", group_id=g2["id"], endpoint="https://example.invalid/2")
    registry.register(domain["id"], "S3", endpoint="https://example.invalid/3")

    user = gov.create_user("alice", password="pw")
    gov.add_membership(user["id"], domain["id"])
    viewer = gov.store.get_role_by_name("viewer")
    # 域级 viewer（有 service.read）但未授服务分组 → 回落域内全集。
    gov.grant_role(user["id"], viewer["id"], domain_id=domain["id"])
    assert {s["name"] for s in registry.visible(_person(user, gov, [domain["id"]]))} == \
        {"S1", "S2", "S3"}

    # 一旦授了组，可见性按组收窄（旧语义，P0 保留）。
    gov.grant_role(user["id"], viewer["id"], domain_id=domain["id"], group_id=g1["id"])
    assert {s["name"] for s in registry.visible(_person(user, gov, [domain["id"]]))} == {"S1"}

    gov.grant_role(user["id"], viewer["id"], domain_id=domain["id"], group_id=g2["id"])
    assert {s["name"] for s in registry.visible(_person(user, gov, [domain["id"]]))} == {"S1", "S2"}


def test_service_visible_cross_domain_group(config):
    gov = Governance(config)
    gov.bootstrap(admin_password="pw")
    d1 = gov.list_domains()[0]
    d2 = gov.create_domain("team", "团队域")
    registry = ServiceRegistry(gov.store)
    viewer = gov.store.get_role_by_name("viewer")
    gx = gov.create_group(None, "service", "跨域服务组")
    registry.register(d1["id"], "SX", group_id=gx["id"], endpoint="https://example.invalid/x")
    registry.register(d1["id"], "SLocal", endpoint="https://example.invalid/l")

    # d1 用户未授组 → 回落 d1 全集（含归属 d1 的跨域组成员）。
    alice = gov.create_user("alice", password="pw")
    gov.add_membership(alice["id"], d1["id"])
    gov.grant_role(alice["id"], viewer["id"], domain_id=d1["id"])
    assert {s["name"] for s in registry.visible(_person(alice, gov, [d1["id"]]))} == \
        {"SX", "SLocal"}

    # d2 用户被授跨域组 gx → 可见归属 d1 的 SX（跨域分组成员一并可见，不做域预筛）。
    bob = gov.create_user("bob", password="pw")
    gov.add_membership(bob["id"], d2["id"])
    gov.grant_role(bob["id"], viewer["id"], domain_id=d2["id"], group_id=gx["id"])
    assert {s["name"] for s in registry.visible(_person(bob, gov, [d2["id"]]))} == {"SX"}

    # d2 用户未授组 → 只看 d2（d1 的服务一概不可见）。
    carol = gov.create_user("carol", password="pw")
    gov.add_membership(carol["id"], d2["id"])
    gov.grant_role(carol["id"], viewer["id"], domain_id=d2["id"])
    assert registry.visible(_person(carol, gov, [d2["id"]])) == []


def test_service_visible_account_and_bypass(config):
    gov = Governance(config)
    gov.bootstrap(admin_password="pw")
    domain = gov.list_domains()[0]
    registry = ServiceRegistry(gov.store)
    service = registry.register(domain["id"], "S", endpoint="https://example.invalid/s")

    service_identity = Identity("bot", "bot", "service", False, domain["id"],
                                frozenset({domain["id"]}), domain["id"], frozenset(), "jwt")
    assert not service_visible(gov.store, service_identity, service)

    platform = Identity("admin", "admin", "person", True, None, frozenset(), None, frozenset(), "jwt")
    assert service_visible(gov.store, platform, service)

    bootstrap = Identity("admin", "admin", "bootstrap", True, None, frozenset(), None,
                         frozenset(), "token")
    assert service_visible(gov.store, bootstrap, service)


def test_registry_register_cross_domain_group_and_domain_mismatch(config):
    gov = Governance(config)
    gov.bootstrap(admin_password="pw")
    d1 = gov.list_domains()[0]
    d2 = gov.create_domain("team", "团队域")
    registry = ServiceRegistry(gov.store)
    gx = gov.create_group(None, "service", "跨域服务组")
    g2 = gov.create_group(d2["id"], "service", "D2组")

    sx = registry.register(d1["id"], "SX", group_id=gx["id"], endpoint="https://example.invalid/x")
    assert sx["group_id"] == gx["id"]

    with pytest.raises(ValueError, match="分组不属于该域"):
        registry.register(d1["id"], "Bad", group_id=g2["id"], endpoint="https://example.invalid/b")


def test_gateway_call_visibility_enforced(config):
    gov = Governance(config)
    gov.bootstrap(admin_password="pw")
    domain = gov.list_domains()[0]
    registry = ServiceRegistry(gov.store)
    gateway = Gateway(gov, registry)
    g1 = gov.create_group(domain["id"], "service", "G1")
    g2 = gov.create_group(domain["id"], "service", "G2")
    s2 = registry.register(domain["id"], "S2", group_id=g2["id"], endpoint="https://example.invalid/2")

    user = gov.create_user("alice", password="pw")
    gov.add_membership(user["id"], domain["id"])
    viewer = gov.store.get_role_by_name("viewer")
    gov.grant_role(user["id"], viewer["id"], domain_id=domain["id"], group_id=g1["id"])
    identity = _person(user, gov, [domain["id"]])

    with pytest.raises(PermissionError, match="服务不可见"):
        gateway.call(service_id=s2["id"], tool="x", arguments={}, user_id=user["id"],
                     identity=identity)


def test_grants_list_and_revoke_http(config, monkeypatch):
    """权限可更改：列出某用户现有角色/权限授权，撤销后再授予即可（授权不可原地改）。"""
    monkeypatch.setenv("AGENT_BASE_ADMIN_PASSWORD", "fixture-admin-pw")
    from agent_base.web import create_app
    with TestClient(create_app(config, background=False)) as client:
        admin_h = {"Authorization": "Bearer " + client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "fixture-admin-pw"}).json()["token"]}
        d1 = next(d for d in client.get("/api/v1/domains", headers=admin_h).json()
                  if d["code"] == "default")
        bob = client.post("/api/v1/users", headers=admin_h,
                          json={"username": "grant-bob", "password": "bob-pw"}).json()
        roles = client.get("/api/v1/roles", headers=admin_h).json()
        viewer = next(r for r in roles if r["name"] == "viewer")
        g1 = client.post("/api/v1/groups", headers=admin_h,
                         json={"domain_id": d1["id"], "kind": "service", "name": "G1"}).json()

        rg = client.post("/api/v1/grants/roles", headers=admin_h,
                         json={"user_id": bob["id"], "role_id": viewer["id"], "domain_id": d1["id"],
                               "group_id": g1["id"]}).json()
        pg = client.post("/api/v1/grants/permissions", headers=admin_h,
                         json={"user_id": bob["id"], "permission": "service.read",
                               "domain_id": d1["id"]}).json()

        grants = client.get(f"/api/v1/users/{bob['id']}/grants", headers=admin_h).json()
        assert {g["id"] for g in grants["roles"]} == {rg["id"]}
        assert {g["id"] for g in grants["permissions"]} == {pg["id"]}

        # 撤销角色授权后，列表只剩直授权限；再撤销权限则二者皆空。
        client.delete(f"/api/v1/grants/roles/{rg['id']}", headers=admin_h)
        grants = client.get(f"/api/v1/users/{bob['id']}/grants", headers=admin_h).json()
        assert grants["roles"] == []
        assert {g["id"] for g in grants["permissions"]} == {pg["id"]}

        client.delete(f"/api/v1/grants/permissions/{pg['id']}", headers=admin_h)
        grants = client.get(f"/api/v1/users/{bob['id']}/grants", headers=admin_h).json()
        assert grants["roles"] == [] and grants["permissions"] == []

        # 非授权管理者不能读取他人授权清单。
        bob_h = {"Authorization": "Bearer " + client.post(
            "/api/v1/auth/login", json={"username": "grant-bob", "password": "bob-pw"}).json()["token"]}
        assert client.get(f"/api/v1/users/{bob['id']}/grants", headers=bob_h).status_code == 403


def test_platform_admin_permissions_immutable(config, monkeypatch):
    """平台管理员的权限不可被修改：不可撤销其 platform_admin 角色，也不可再授角色/直授权限。"""
    monkeypatch.setenv("AGENT_BASE_ADMIN_PASSWORD", "fixture-admin-pw")
    from agent_base.web import create_app
    with TestClient(create_app(config, background=False)) as client:
        admin_h = {"Authorization": "Bearer " + client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "fixture-admin-pw"}).json()["token"]}
        roles = client.get("/api/v1/roles", headers=admin_h).json()
        platform = next(r for r in roles if r["name"] == "platform_admin")
        viewer = next(r for r in roles if r["name"] == "viewer")

        gov = client.app.state.governance
        admin_user = gov.store.get_user_by_username("admin")

        # 清单标记 protected，platform_admin 授权不可撤销。
        grants = client.get(f"/api/v1/users/{admin_user['id']}/grants", headers=admin_h).json()
        assert grants["protected"] is True
        pa_grant = next(g for g in grants["roles"] if g["role_name"] == "platform_admin")
        assert client.delete(f"/api/v1/grants/roles/{pa_grant['id']}", headers=admin_h).status_code == 403

        # 也不能再给平台管理员授角色 / 直授权限。
        assert client.post("/api/v1/grants/roles", headers=admin_h,
                           json={"user_id": admin_user["id"], "role_id": viewer["id"]}).status_code == 403
        assert client.post("/api/v1/grants/permissions", headers=admin_h,
                           json={"user_id": admin_user["id"],
                                 "permission": "service.read"}).status_code == 403

        # 普通用户仍可正常撤销（保护不误伤）。
        bob = client.post("/api/v1/users", headers=admin_h,
                          json={"username": "bob", "password": "bob-pw"}).json()
        rg = client.post("/api/v1/grants/roles", headers=admin_h,
                         json={"user_id": bob["id"], "role_id": viewer["id"]}).json()
        assert client.delete(f"/api/v1/grants/roles/{rg['id']}", headers=admin_h).status_code == 200


def test_admin_services_http(config, monkeypatch):
    monkeypatch.setenv("AGENT_BASE_ADMIN_PASSWORD", "fixture-admin-pw")
    from agent_base.web import create_app
    with TestClient(create_app(config, background=False)) as client:
        admin_h = {"Authorization": "Bearer " + client.post(
            "/api/v1/auth/login",
            json={"username": "admin", "password": "fixture-admin-pw"}).json()["token"]}
        domains = client.get("/api/v1/domains", headers=admin_h).json()
        d1 = next(d for d in domains if d["code"] == "default")
        d2 = client.post("/api/v1/domains", headers=admin_h,
                         json={"code": "team", "name": "团队域"}).json()

        gx = client.post("/api/v1/groups", headers=admin_h,
                         json={"domain_id": None, "kind": "service", "name": "跨域服务组"}).json()
        svc_x = client.post("/api/v1/registry/services", headers=admin_h,
                            json={"domain_id": d1["id"], "name": "跨域服务", "group_id": gx["id"],
                                  "endpoint": "https://example.invalid/x"}).json()
        assert svc_x["group_id"] == gx["id"]

        g1 = client.post("/api/v1/groups", headers=admin_h,
                         json={"domain_id": d1["id"], "kind": "service", "name": "G1"}).json()
        svc1 = client.post("/api/v1/registry/services", headers=admin_h,
                           json={"domain_id": d1["id"], "name": "S1", "group_id": g1["id"],
                                 "endpoint": "https://example.invalid/1"}).json()
        svc2 = client.post("/api/v1/registry/services", headers=admin_h,
                           json={"domain_id": d1["id"], "name": "S2",
                                 "endpoint": "https://example.invalid/2"}).json()

        # 普通用户无 service.write → 注册 403。
        bob_user = client.post("/api/v1/users", headers=admin_h,
                               json={"username": "bob", "password": "bob-pw"}).json()
        bob_h = {"Authorization": "Bearer " + client.post(
            "/api/v1/auth/login", json={"username": "bob", "password": "bob-pw"}).json()["token"]}
        assert client.post("/api/v1/registry/services", headers=bob_h,
                           json={"domain_id": d1["id"], "name": "X",
                                 "endpoint": "https://example.invalid/x"}).status_code == 403

        # 域管理员：本域注册允许，跨域注册 403，列表按可域过滤。
        created = client.post("/api/v1/users", headers=admin_h,
                              json={"username": "da", "password": "da-pw", "home_domain_id": d1["id"]})
        da = created.json()
        roles = client.get("/api/v1/roles", headers=admin_h).json()
        domain_admin = next(r for r in roles if r["name"] == "domain_admin")
        client.post("/api/v1/grants/roles", headers=admin_h,
                    json={"user_id": da["id"], "role_id": domain_admin["id"], "domain_id": d1["id"]})
        client.post("/api/v1/memberships", headers=admin_h,
                    json={"user_id": da["id"], "domain_id": d1["id"]})
        da_h = {"Authorization": "Bearer " + client.post(
            "/api/v1/auth/login", json={"username": "da", "password": "da-pw"}).json()["token"],
            "x-domain-id": d1["id"]}
        assert client.post("/api/v1/registry/services", headers=da_h,
                           json={"domain_id": d1["id"], "name": "DASvc",
                                 "endpoint": "https://example.invalid/da"}).status_code == 201
        assert client.post("/api/v1/registry/services", headers=da_h,
                           json={"domain_id": d2["id"], "name": "X",
                                 "endpoint": "https://example.invalid/x"}).status_code == 403

        client.post("/api/v1/registry/services", headers=admin_h,
                    json={"domain_id": d2["id"], "name": "D2Svc",
                          "endpoint": "https://example.invalid/d2"})
        da_list = client.get("/api/v1/registry/services", headers=da_h).json()
        names = {s["name"] for s in da_list}
        assert {"DASvc", "S1", "S2", "跨域服务"} <= names
        assert "D2Svc" not in names

        # 按「权限域 + 群组」收窄：bob 授 viewer（域级）+ G1（组级）→ 仅见 S1。
        viewer = next(r for r in roles if r["name"] == "viewer")
        client.post("/api/v1/memberships", headers=admin_h,
                    json={"user_id": bob_user["id"], "domain_id": d1["id"]})
        client.post("/api/v1/grants/roles", headers=admin_h,
                    json={"user_id": bob_user["id"], "role_id": viewer["id"], "domain_id": d1["id"]})
        client.post("/api/v1/grants/roles", headers=admin_h,
                    json={"user_id": bob_user["id"], "role_id": viewer["id"], "domain_id": d1["id"],
                          "group_id": g1["id"]})
        bob_h2 = {**bob_h, "x-domain-id": d1["id"]}
        bob_list = client.get("/api/v1/registry/services", headers=bob_h2).json()
        assert {s["name"] for s in bob_list} == {"S1"}
        # 单服务读 / 健康检查同样按可见性收窄。
        assert client.get(f"/api/v1/registry/services/{svc1['id']}", headers=bob_h2).status_code == 200
        assert client.get(f"/api/v1/registry/services/{svc2['id']}", headers=bob_h2).status_code == 403
