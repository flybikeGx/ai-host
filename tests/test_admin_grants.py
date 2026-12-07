"""Admin 权限治理面：资源群组（跨域分组 + 作用域下探 + 用户群组授予）。

覆盖 groups.domain_id 允许 NULL 的迁移、跨域分组仅平台管理员、domain_admin
作用域下探、以及 user_granted_groups 的并集求值。
"""
from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

from agent_base.governance.service import Governance
from agent_base.governance.store import ControlStore


def test_groups_migration_allows_cross_domain(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    conn = sqlite3.connect(root / "control.sqlite")
    conn.execute("CREATE TABLE groups (id TEXT PRIMARY KEY, domain_id TEXT NOT NULL,"
                 " kind TEXT NOT NULL DEFAULT 'service', name TEXT NOT NULL,"
                 " description TEXT NOT NULL DEFAULT '')")
    conn.execute("INSERT INTO groups(id,domain_id,kind,name,description)"
                 " VALUES('legacy','d-old','service','旧分组','')")
    conn.commit()
    conn.close()

    store = ControlStore(root)
    # 旧行保留，且 domain_id 已允许 NULL（重建后）。
    assert store.get_group("legacy")["domain_id"] == "d-old"
    cross = store.create_group(None, "service", "跨域分组")
    assert cross["domain_id"] is None
    names = {g["name"] for g in store.list_groups()}
    assert {"旧分组", "跨域分组"} <= names
    # 按域列出时跨域分组也可见。
    assert any(g["name"] == "跨域分组" for g in store.list_groups("d-old"))


def test_cross_domain_group_create_and_user_granted_groups(config):
    gov = Governance(config)
    gov.bootstrap(admin_password="pw")
    domain = gov.list_domains()[0]

    cross = gov.create_group(None, "agent", "全局核心 Agent")
    local = gov.create_group(domain["id"], "service", "网关服务组")

    user = gov.create_user("alice", password="pw")
    viewer = gov.store.get_role_by_name("viewer")
    gov.grant_role(user["id"], viewer["id"], domain_id=domain["id"], group_id=cross["id"])

    granted = gov.list_user_groups(user["id"])
    assert [g["id"] for g in granted] == [cross["id"]]
    assert gov.list_user_groups(user["id"], kind="service") == []
    assert [g["id"] for g in gov.list_user_groups(user["id"], kind="agent")] == [cross["id"]]
    assert local["id"] not in {g["id"] for g in granted}


def test_http_group_scope_down(config, monkeypatch):
    monkeypatch.setenv("AGENT_BASE_ADMIN_PASSWORD", "fixture-admin-pw")
    from agent_base.web import create_app
    with TestClient(create_app(config, background=False)) as client:
        admin_login = client.post("/api/v1/auth/login",
                                  json={"username": "admin", "password": "fixture-admin-pw"})
        admin_h = {"Authorization": "Bearer " + admin_login.json()["token"]}

        domains = client.get("/api/v1/domains", headers=admin_h).json()
        d1 = next(d for d in domains if d["code"] == "default")
        d2 = client.post("/api/v1/domains", headers=admin_h,
                         json={"code": "team", "name": "团队域"}).json()

        created = client.post("/api/v1/users", headers=admin_h,
                              json={"username": "da", "password": "da-pw", "home_domain_id": d1["id"]})
        da = created.json()
        # 授 domain_admin 于 d1
        roles = client.get("/api/v1/roles", headers=admin_h).json()
        domain_admin = next(r for r in roles if r["name"] == "domain_admin")
        client.post("/api/v1/grants/roles", headers=admin_h,
                    json={"user_id": da["id"], "role_id": domain_admin["id"], "domain_id": d1["id"]})
        client.post("/api/v1/memberships", headers=admin_h,
                    json={"user_id": da["id"], "domain_id": d1["id"]})

        da_login = client.post("/api/v1/auth/login",
                               json={"username": "da", "password": "da-pw"})
        da_h = {"Authorization": "Bearer " + da_login.json()["token"], "x-domain-id": d1["id"]}

        # 本域分组：允许
        ok = client.post("/api/v1/groups", headers=da_h,
                         json={"domain_id": d1["id"], "kind": "agent", "name": "本域 Agent 组"})
        assert ok.status_code == 201

        # 其他域：403
        other = client.post("/api/v1/groups", headers=da_h,
                            json={"domain_id": d2["id"], "kind": "agent", "name": "越域组"})
        assert other.status_code == 403

        # 跨域分组：403（仅平台管理员）
        cross = client.post("/api/v1/groups", headers=da_h,
                            json={"domain_id": None, "kind": "agent", "name": "跨域组"})
        assert cross.status_code == 403

        # 平台管理员可建跨域分组
        admin_cross = client.post("/api/v1/groups", headers=admin_h,
                                  json={"domain_id": None, "kind": "agent", "name": "平台跨域组"})
        assert admin_cross.status_code == 201
        assert admin_cross.json()["domain_id"] is None

        # 普通用户无权管理分组
        client.post("/api/v1/users", headers=admin_h,
                    json={"username": "bob", "password": "bob-pw"})
        bob_login = client.post("/api/v1/auth/login",
                                json={"username": "bob", "password": "bob-pw"})
        bob_h = {"Authorization": "Bearer " + bob_login.json()["token"]}
        assert client.post("/api/v1/groups", headers=bob_h,
                           json={"domain_id": d1["id"], "kind": "agent", "name": "x"}).status_code == 403


def test_store_rejects_unknown_group_kind(config):
    gov = Governance(config)
    gov.bootstrap(admin_password="pw")
    domain = gov.list_domains()[0]
    with pytest.raises(ValueError, match="kind"):
        gov.create_group(domain["id"], "gateway", "x")
    with pytest.raises(ValueError, match="kind"):
        gov.create_group(None, "bogus", "x")


def test_group_update_delete_revokes_grants(config):
    gov = Governance(config)
    gov.bootstrap(admin_password="pw")
    domain = gov.list_domains()[0]
    group = gov.create_group(domain["id"], "agent", "待删组")
    user = gov.create_user("alice", password="pw")
    viewer = gov.store.get_role_by_name("viewer")
    grant = gov.grant_role(user["id"], viewer["id"], domain_id=domain["id"], group_id=group["id"])

    updated = gov.update_group(group["id"], name="改名", description="描述")
    assert updated["name"] == "改名"

    gov.delete_group(group["id"])
    with pytest.raises(ValueError):
        gov.store.get_group(group["id"])
    # 指向该分组的授权被吊销（收窄不能因删组而放大成全域）。
    roles = gov.list_user_roles(user["id"])
    assert grant["id"] not in {r["id"] for r in roles}


def test_group_members_service_and_agent(config, monkeypatch):
    monkeypatch.setenv("AGENT_BASE_ADMIN_PASSWORD", "fixture-admin-pw")
    from agent_base.web import create_app
    from agent_base.store import Store
    with TestClient(create_app(config, background=False)) as client:
        admin_login = client.post("/api/v1/auth/login",
                                  json={"username": "admin", "password": "fixture-admin-pw"})
        admin_h = {"Authorization": "Bearer " + admin_login.json()["token"]}
        domains = client.get("/api/v1/domains", headers=admin_h).json()
        d1 = next(d for d in domains if d["code"] == "default")

        service_group = client.post("/api/v1/groups", headers=admin_h,
                                    json={"domain_id": d1["id"], "kind": "service", "name": "网关服务组"}).json()
        agent_group = client.post("/api/v1/groups", headers=admin_h,
                                  json={"domain_id": d1["id"], "kind": "agent", "name": "核心 Agent 组"}).json()

        # 注册一个服务并加入 service 分组
        svc = client.post("/api/v1/registry/services", headers=admin_h,
                          json={"domain_id": d1["id"], "name": "订单服务",
                                "endpoint": "https://example.invalid/service"}).json()
        client.put(f"/api/v1/groups/{service_group['id']}/members/{svc['id']}", headers=admin_h)
        members = client.get(f"/api/v1/groups/{service_group['id']}/members", headers=admin_h).json()
        assert [m["id"] for m in members["members"]] == [svc["id"]]

        # 造一个 Agent（repo_installations）并加入 agent 分组
        runs = Store(config.data)
        with runs.connection() as conn:
            conn.execute(
                "INSERT INTO repo_installations(id,repo_id,origin,commit_sha,root,manifest,status,created,"
                "domain_id,group_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("inst-1", "repo1", "https://example.invalid/repo1", "c" * 40, str(config.data),
                 '{"package":{"name":"订单 Agent"},"skills":[],"mcp":{"servers":[]},"task":{"default":"x"}}',
                 "ready", 1.0, d1["id"], None))
        client.put(f"/api/v1/groups/{agent_group['id']}/members/inst-1", headers=admin_h)
        agents = client.get("/api/v1/agents", headers=admin_h).json()
        assert any(a["id"] == "inst-1" and a["group_id"] == agent_group["id"] for a in agents)
        agent_members = client.get(f"/api/v1/groups/{agent_group['id']}/members", headers=admin_h).json()
        assert [m["id"] for m in agent_members["members"]] == ["inst-1"]

        # 移出分组
        client.delete(f"/api/v1/groups/{agent_group['id']}/members/inst-1", headers=admin_h)
        assert client.get(f"/api/v1/groups/{agent_group['id']}/members", headers=admin_h).json()["members"] == []

        # 删除分组会回收成员引用（service 回落未分组）
        client.delete(f"/api/v1/groups/{service_group['id']}", headers=admin_h)
        svc_after = client.get(f"/api/v1/registry/services/{svc['id']}", headers=admin_h).json()
        assert svc_after["group_id"] is None


def test_targets_narrowing_by_agent_group(config):
    from agent_base.conversations import Conversations
    from agent_base.identity import Identity
    from agent_base.governance.service import Governance as GovService
    from agent_base.store import Store

    gov = GovService(config)
    gov.bootstrap(admin_password="pw")
    domain = gov.list_domains()[0]
    group_a = gov.create_group(domain["id"], "agent", "A 组")
    group_b = gov.create_group(domain["id"], "agent", "B 组")

    user = gov.create_user("alice", password="pw")
    viewer = gov.store.get_role_by_name("viewer")
    gov.add_membership(user["id"], domain["id"])
    gov.grant_role(user["id"], viewer["id"], domain_id=domain["id"])

    runs = Store(config.data)
    from agent_base.chat_migration import migrate_chat
    migrate_chat(runs, gov.store)  # 补齐 repo_installations.domain_id / group_id 列
    with runs.connection() as conn:
        for inst, gid, name in (("i-a", group_a["id"], "AgentA"), ("i-b", group_b["id"], "AgentB"),
                                ("i-none", None, "AgentNone")):
            conn.execute(
                "INSERT INTO repo_installations(id,repo_id,origin,commit_sha,root,manifest,status,created,"
                "domain_id,group_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (inst, "repo-" + name, "https://example.invalid/" + name, "c" * 40, str(config.data),
                 '{"package":{"name":"%s"},"skills":[],"mcp":{"servers":[]},"task":{"default":"x"}}' % name,
                 "ready", 1.0, domain["id"], gid))

    conversations = Conversations(config)
    conversations.governance_store = gov.store

    # 未授组：回落域内全集（3 个 Agent）。
    identity = Identity(user["id"], "alice", "person", False, domain["id"],
                        frozenset({domain["id"]}), domain["id"],
                        frozenset(gov.effective_permissions(user["id"], domain["id"])), "jwt")
    names = {t["name"] for t in conversations.targets(identity, default_domain_id=domain["id"])["targets"] if t["kind"] == "repo"}
    assert names == {"AgentA", "AgentB", "AgentNone"}

    # 授 A 组：收窄到并集 = 仅 AgentA。
    gov.grant_role(user["id"], viewer["id"], domain_id=domain["id"], group_id=group_a["id"])
    names = {t["name"] for t in conversations.targets(identity, default_domain_id=domain["id"])["targets"] if t["kind"] == "repo"}
    assert names == {"AgentA"}

    # 再授 B 组：并集 = A + B。
    gov.grant_role(user["id"], viewer["id"], domain_id=domain["id"], group_id=group_b["id"])
    names = {t["name"] for t in conversations.targets(identity, default_domain_id=domain["id"])["targets"] if t["kind"] == "repo"}
    assert names == {"AgentA", "AgentB"}
