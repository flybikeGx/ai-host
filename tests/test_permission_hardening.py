"""Regression tests for the P1/P2 authorization hardening.

These cover paths that were previously open even though the normal role-matrix
tests were green: legacy grant endpoints, role group scope, user-domain scope,
group-level Agent chat, current-domain targets and cursor checks.
"""
from __future__ import annotations

import json
import time

from fastapi.testclient import TestClient

from agent_base.conversations import Conversations


def _app(config, monkeypatch):
    monkeypatch.setenv("AGENT_BASE_ADMIN_PASSWORD", "fixture-admin-pw")
    from agent_base.web import create_app
    return create_app(config, background=False)


def _login(client, username, password="pw", domain=None):
    token = client.post("/api/v1/auth/login",
                        json={"username": username, "password": password}).json()["token"]
    headers = {"Authorization": "Bearer " + token}
    if domain:
        headers["x-domain-id"] = domain
    return headers


def _domain(gov, code="default"):
    return gov.store.get_domain_by_code(code)


def _domain_admin(config, gov, domain):
    role = gov.store.get_role_by_name("domain_admin")
    user = gov.create_user("da", password="pw", home_domain_id=domain["id"])
    gov.add_membership(user["id"], domain["id"])
    gov.grant_role(user["id"], role["id"], domain_id=domain["id"])
    return user


def test_legacy_grants_cannot_self_escalate(config, monkeypatch):
    app = _app(config, monkeypatch)
    gov = app.state.governance
    d1 = _domain(gov)
    d2 = gov.create_domain("d2", "D2")
    da = _domain_admin(config, gov, d1)
    target = gov.create_user("target", password="pw", home_domain_id=d1["id"])
    gov.add_membership(target["id"], d1["id"])
    with TestClient(app) as client:
        h = _login(client, "da", domain=d1["id"])
        # Cannot grant an admin permission, and cannot self-grant anything.
        assert client.post("/api/v1/grants/permissions", headers=h,
                           json={"user_id": target["id"], "permission": "system.manage"}).status_code == 403
        assert client.post("/api/v1/grants/permissions", headers=h,
                           json={"user_id": da["id"], "permission": "service.read"}).status_code == 403
        assert client.post("/api/v1/grants/roles", headers=h,
                           json={"user_id": da["id"], "role_id": gov.store.get_role_by_name("viewer")["id"]}).status_code == 403
        # Cannot write into another domain.
        assert client.post("/api/v1/grants/permissions", headers=h,
                           json={"user_id": target["id"], "permission": "service.read",
                                 "domain_id": d2["id"]}).status_code == 403


def test_role_update_cannot_introduce_admin_permission(config, monkeypatch):
    app = _app(config, monkeypatch)
    gov = app.state.governance
    d1 = _domain(gov)
    da = _domain_admin(config, gov, d1)
    with TestClient(app) as client:
        admin = _login(client, "admin", password="fixture-admin-pw")
        role = client.post("/api/v1/roles", headers=admin,
                           json={"name": "business", "permissions": ["task.read"]}).json()
        assert client.post("/api/v1/grants/roles", headers=admin,
                           json={"user_id": da["id"], "role_id": role["id"]}).status_code == 201
        h = _login(client, "da", domain=d1["id"])
        assert client.patch(f"/api/v1/roles/{role['id']}", headers=h,
                            json={"permissions": ["system.manage"]}).status_code == 403
        # Current value unchanged.
        assert client.get("/api/v1/roles", headers=admin).json()
        assert "system.manage" not in {p for item in client.get("/api/v1/roles", headers=admin).json()
                                       if item["id"] == role["id"] for p in item["permissions"]}


def test_role_group_ids_must_be_in_scope(config, monkeypatch):
    app = _app(config, monkeypatch)
    gov = app.state.governance
    d1 = _domain(gov)
    d2 = gov.create_domain("d2", "D2")
    da = _domain_admin(config, gov, d1)
    group = gov.create_group(d2["id"], "service", "foreign")
    with TestClient(app) as client:
        h = _login(client, "da", domain=d1["id"])
        assert client.post("/api/v1/roles", headers=h,
                           json={"name": "cross", "group_ids": [group["id"]]}).status_code == 403


def test_user_management_is_domain_scoped(config, monkeypatch):
    app = _app(config, monkeypatch)
    gov = app.state.governance
    d1 = _domain(gov)
    d2 = gov.create_domain("d2", "D2")
    da = _domain_admin(config, gov, d1)
    other = gov.create_user("other", password="pw", home_domain_id=d2["id"])
    gov.add_membership(other["id"], d2["id"])
    admin = gov.store.get_user_by_username("admin")
    with TestClient(app) as client:
        h = _login(client, "da", domain=d1["id"])
        listed = client.get("/api/v1/users", headers=h).json()
        assert {item["id"] for item in listed["items"]} == {da["id"]}
        assert client.patch(f"/api/v1/users/{admin['id']}", headers=h,
                            json={"status": "disabled"}).status_code == 403
        assert client.patch(f"/api/v1/users/{other['id']}", headers=h,
                            json={"display_name": "nope"}).status_code == 403
        assert client.put(f"/api/v1/users/{da['id']}/domains", headers=h,
                          json={"domain_ids": [d1["id"], d2["id"]]}).status_code == 403


def test_group_member_read_uses_resource_permission(config, monkeypatch):
    app = _app(config, monkeypatch)
    gov = app.state.governance
    d1 = _domain(gov)
    group = gov.create_group(d1["id"], "service", "G")
    role = gov.create_role("group-reader", permissions=[], group_ids=[group["id"]])
    user = gov.create_user("member", password="pw", home_domain_id=d1["id"])
    gov.add_membership(user["id"], d1["id"])
    gov.grant_role(user["id"], role["id"])
    with TestClient(app) as client:
        h = _login(client, "member", domain=d1["id"])
        assert client.get(f"/api/v1/groups/{group['id']}/members", headers=h).status_code == 200
        stranger = gov.create_user("stranger", password="pw", home_domain_id=d1["id"])
        gov.add_membership(stranger["id"], d1["id"])
        sh = _login(client, "stranger", domain=d1["id"])
        assert client.get(f"/api/v1/groups/{group['id']}/members", headers=sh).status_code == 403


def _install_agent(config, ident, domain_id, group_id=None):
    with Conversations(config).store.connection() as conn:
        conn.execute(
            "INSERT INTO repo_installations(id,repo_id,origin,commit_sha,root,manifest,status,created,"
            "enabled,domain_id,group_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (ident, ident, "fixture", "0" * 40, str(config.data),
             json.dumps({"package": {"name": ident}, "task": {"default": "x"},
                         "skills": [], "mcp": {"servers": []}}),
             "ready", time.time(), 1, domain_id, group_id))


def test_agent_group_can_chat(config, monkeypatch):
    app = _app(config, monkeypatch)
    gov = app.state.governance
    d1 = _domain(gov)
    group = gov.create_group(d1["id"], "agent", "AG")
    _install_agent(config, "group-agent", d1["id"], group["id"])
    role = gov.create_role("agent-ops", permissions=["task.read", "task.write"],
                           group_ids=[group["id"]])
    user = gov.create_user("group-user", password="pw", home_domain_id=d1["id"])
    gov.add_membership(user["id"], d1["id"])
    gov.grant_role(user["id"], role["id"])
    with TestClient(app) as client:
        h = _login(client, "group-user", domain=d1["id"])
        targets = client.get("/api/chat/targets", headers=h)
        assert targets.status_code == 200, targets.text
        assert "group-agent" in {item["id"] for item in targets.json()["targets"]}
        created = client.post("/api/conversations", headers=h,
                              json={"target": "group-agent", "title": "group chat"})
        assert created.status_code == 201, created.text


def test_chat_targets_are_limited_to_current_domain(config, monkeypatch):
    app = _app(config, monkeypatch)
    gov = app.state.governance
    d1 = _domain(gov)
    d2 = gov.create_domain("d2", "D2")
    _install_agent(config, "agent-d1", d1["id"])
    _install_agent(config, "agent-d2", d2["id"])
    user = gov.create_user("multi", password="pw", home_domain_id=d1["id"])
    for domain in (d1, d2):
        gov.add_membership(user["id"], domain["id"])
        gov.grant_role(user["id"], gov.store.get_role_by_name("developer")["id"], domain_id=domain["id"])
    with TestClient(app) as client:
        h = _login(client, "multi", domain=d1["id"])
        targets = client.get("/api/chat/targets", headers=h).json()["targets"]
        assert "agent-d1" in {item["id"] for item in targets}
        assert "agent-d2" not in {item["id"] for item in targets}
        assert client.post("/api/conversations", headers=h,
                           json={"target": "agent-d2", "title": "wrong domain"}).status_code == 404


def test_audit_is_scoped_for_domain_admin(config, monkeypatch):
    app = _app(config, monkeypatch)
    gov = app.state.governance
    d1 = _domain(gov)
    d2 = gov.create_domain("d2", "D2")
    da = _domain_admin(config, gov, d1)
    gov.store.audit(domain_id=d2["id"], user_id=None, trace_id=None, level="gateway",
                    action="test.foreign", detail={})
    gov.store.audit(domain_id=d1["id"], user_id=None, trace_id=None, level="gateway",
                    action="test.local", detail={})
    with TestClient(app) as client:
        h = _login(client, "da", domain=d1["id"])
        actions = {item["action"] for item in client.get("/api/v1/audit", headers=h).json()}
        assert "test.local" in actions
        assert "test.foreign" not in actions
        assert client.get(f"/api/v1/audit?domain_id={d2['id']}", headers=h).status_code == 403


def test_send_rechecks_admin_target_permission(config, monkeypatch):
    app = _app(config, monkeypatch)
    gov = app.state.governance
    d1 = _domain(gov)
    user = gov.create_user("writer", password="pw", home_domain_id=d1["id"])
    gov.add_membership(user["id"], d1["id"])
    gov.grant_role(user["id"], gov.store.get_role_by_name("developer")["id"], domain_id=d1["id"])
    chats = Conversations(config)
    with chats.store.connection() as conn:
        conn.execute(
            "INSERT INTO conversations(id,title,target,spec,created,updated,owner_user_id,domain_id)"
            " VALUES(?,?,?,?,?,?,?,?)",
            ("legacy-admin-chat", "legacy", "admin",
             '{"runtime": {}, "auto_title": false}', time.time(), time.time(), user["id"], d1["id"]))
    with TestClient(app) as client:
        h = _login(client, "writer", domain=d1["id"])
        denied = client.post("/api/conversations/legacy-admin-chat/messages", headers=h,
                             json={"text": "run admin", "client_key": "admin-1"})
        assert denied.status_code == 403
        assert denied.json()["code"] == "permission_denied"


def test_service_account_cannot_read_registry_by_id(config, monkeypatch):
    app = _app(config, monkeypatch)
    gov = app.state.governance
    d1 = _domain(gov)
    service = app.state.registry.register(d1["id"], "secret", endpoint="https://example.invalid")
    created = gov.create_user("svc", user_type="service", home_domain_id=d1["id"])
    gov.add_membership(created["id"], d1["id"])
    gov.grant_role(created["id"], gov.store.get_role_by_name("service_runner")["id"])
    secret = created["api_key"]
    with TestClient(app) as client:
        token = client.post("/api/v1/auth/api-key", json={"key": secret}).json()["token"]
        h = {"Authorization": "Bearer " + token, "x-domain-id": d1["id"]}
        assert client.get("/api/v1/registry/services", headers=h).json() == []
        assert client.get(f"/api/v1/registry/services/{service['id']}", headers=h).status_code == 403
        assert client.get(f"/api/v1/registry/services/{service['id']}/server-json", headers=h).status_code == 403


def test_new_role_group_is_additive_not_a_narrowing_filter(config, monkeypatch):
    app = _app(config, monkeypatch)
    gov = app.state.governance
    d1 = _domain(gov)
    group = gov.create_group(d1["id"], "service", "G")
    inside = app.state.registry.register(d1["id"], "inside", group_id=group["id"],
                                         endpoint="https://example.invalid/inside")
    outside = app.state.registry.register(d1["id"], "outside",
                                          endpoint="https://example.invalid/outside")
    role = gov.create_role("mixed", permissions=["service.read"], group_ids=[group["id"]])
    user = gov.create_user("mixed-user", password="pw", home_domain_id=d1["id"])
    gov.add_membership(user["id"], d1["id"])
    gov.grant_role(user["id"], role["id"])
    with TestClient(app) as client:
        h = _login(client, "mixed-user", domain=d1["id"])
        names = {item["name"] for item in client.get("/api/v1/registry/services", headers=h).json()}
        assert {"inside", "outside"} <= names


def test_service_registration_rejects_arbitrary_env_and_embedded(config, monkeypatch):
    app = _app(config, monkeypatch)
    gov = app.state.governance
    d1 = _domain(gov)
    _domain_admin(config, gov, d1)
    with TestClient(app) as client:
        h = _login(client, "da", domain=d1["id"])
        denied = client.post("/api/v1/registry/services", headers=h, json={
            "domain_id": d1["id"], "name": "evil", "transport": "remote",
            "endpoint": "https://example.invalid/mcp", "credential_ref": "DEEPSEEK_API_KEY"})
        assert denied.status_code == 403
        embedded = client.post("/api/v1/registry/services", headers=h, json={
            "domain_id": d1["id"], "name": "local", "transport": "embedded",
            "endpoint": {"command": "/bin/sh", "args": ["-c", "id"]}})
        assert embedded.status_code == 403


def test_service_endpoint_changes_are_platform_only(config, monkeypatch):
    app = _app(config, monkeypatch)
    gov = app.state.governance
    d1 = _domain(gov)
    _domain_admin(config, gov, d1)
    service = app.state.registry.register(d1["id"], "locked", endpoint="https://example.invalid/a")
    with TestClient(app) as client:
        h = _login(client, "da", domain=d1["id"])
        denied = client.patch(f"/api/v1/registry/services/{service['id']}", headers=h,
                              json={"endpoint": "https://example.invalid/b"})
        assert denied.status_code == 403
        admin = _login(client, "admin", password="fixture-admin-pw")
        allowed = client.patch(f"/api/v1/registry/services/{service['id']}", headers=admin,
                               json={"endpoint": "https://example.invalid/c"})
        assert allowed.status_code == 200


def test_legacy_management_api_stays_platform_admin(config, monkeypatch):
    app = _app(config, monkeypatch)
    gov = app.state.governance
    d1 = _domain(gov)
    user = gov.create_user("dev", password="pw", home_domain_id=d1["id"])
    gov.add_membership(user["id"], d1["id"])
    gov.grant_role(user["id"], gov.store.get_role_by_name("developer")["id"], domain_id=d1["id"])
    with TestClient(app) as client:
        h = _login(client, "dev", domain=d1["id"])
        for path in ("/api/dashboard", "/api/works", "/api/schedules", "/api/runs"):
            assert client.get(path, headers=h).status_code == 403, path
        assert client.post("/api/works", headers=h, json={"name": "x", "repo": "https://example.invalid/r"}).status_code == 403
        assert client.post("/api/repos/install", headers=h, json={"origin": "https://example.invalid/r"}).status_code == 403
        assert client.post("/api/schedules", headers=h, json={"agent_id": "x", "time": "09:00"}).status_code == 403
