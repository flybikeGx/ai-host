"""Per-domain MCP namespaces: registry, view rules, signed grants, introspection.

The view assertions follow the table in docs/McpNamespaceDesign.md §3 one row
at a time; grant checks go through the self-contained package SDK exactly as a
third-party MCP would.
"""
import time
from uuid import uuid4

import pytest

from agent_base import namespaces as ns
from agent_base.governance.service import Governance
from first_party._shared.python import namespaces as sdk

FILES = ns.BUILTIN_POLICIES["file-hub"]


@pytest.fixture
def gov(config):
    governance = Governance(config)
    governance.bootstrap(admin_password="fixture-admin-password")
    default = governance.store.get_domain_by_code("default")
    finance = governance.create_domain("finance", "财务域")
    roles = {name: governance.store.get_role_by_name(name)["id"] for name in ("developer", "viewer")}
    users = {}
    for name, role, domains in (("dev", "developer", [default]), ("viewer", "viewer", [default]),
                                ("both", "viewer", [default, finance])):
        user = governance.create_user(name, password="fixture-password-123", home_domain_id=domains[0]["id"])
        for domain in domains:
            governance.add_membership(user["id"], domain["id"])
            governance.grant_role(user["id"], roles[role], domain_id=domain["id"])
        users[name] = user
    users["admin"] = governance.store.get_user_by_username("admin")
    return {"gov": governance, "store": governance.store, "default": default["id"],
            "finance": finance["id"], "users": users}


def view(gov, principal, policy=FILES):
    return ns.view_for(gov["store"], principal, policy)


def test_registry_lists_domains_plus_platform_and_tracks_changes(gov):
    first = ns.registry(gov["store"])
    ids = [item["id"] for item in first["namespaces"]]
    assert ids[-1] == ns.PLATFORM and gov["default"] in ids and gov["finance"] in ids
    assert all(item["state"] == "active" for item in first["namespaces"])
    gov["gov"].update_domain(gov["finance"], name="财务")
    renamed = ns.registry(gov["store"])
    assert renamed["revision"] != first["revision"]
    # The namespace id is the domain id: a rename never changes it.
    assert [item["id"] for item in renamed["namespaces"]] == ids
    gov["gov"].update_domain(gov["finance"], status="disabled")
    states = {item["id"]: item["state"] for item in ns.registry(gov["store"])["namespaces"]}
    assert states[gov["finance"]] == "readonly"
    assert [i["id"] for i in ns.registry(gov["store"], platform_namespace=False)["namespaces"]] == ids[:-1]


def test_member_reads_own_domain_and_role_lifts_write(gov):
    users = gov["users"]
    dev = view(gov, ns.Principal("user", users["dev"]["id"]))
    assert dev["namespaces"] == {gov["default"]: ["read", "write", "manage"], ns.PLATFORM: ["read"]}
    viewer = view(gov, ns.Principal("user", users["viewer"]["id"]))
    assert viewer["namespaces"] == {gov["default"]: ["read"], ns.PLATFORM: ["read"]}
    both = view(gov, ns.Principal("user", users["both"]["id"], domain_id=gov["finance"]))
    assert set(both["namespaces"]) == {gov["default"], gov["finance"], ns.PLATFORM}
    assert both["home"] == gov["finance"]
    gov["gov"].remove_membership(users["both"]["id"], gov["finance"])
    assert gov["finance"] not in view(gov, ns.Principal("user", users["both"]["id"]))["namespaces"]


def test_platform_admin_manages_every_namespace(gov):
    admin = view(gov, ns.Principal("user", gov["users"]["admin"]["id"]))
    assert set(admin["namespaces"]) == {gov["default"], gov["finance"], ns.PLATFORM}
    assert all(rights == ["read", "write", "manage"] for rights in admin["namespaces"].values())


def test_repo_agent_sees_only_its_installation_domain(gov):
    agent = view(gov, ns.Principal("agent", "repo:fin", agent="repo", domain_id=gov["finance"],
                                   rights=("read",)))
    assert agent == {"home": gov["finance"], "namespaces": {gov["finance"]: ["read"], ns.PLATFORM: ["read"]}}
    # A NULL installation domain is the default domain.
    legacy = view(gov, ns.Principal("agent", "repo:old", agent="repo"))
    assert legacy["home"] == gov["default"] and legacy["namespaces"][gov["default"]] == ["read", "write"]
    # A binding can never lift an Agent to manage.
    lifted = view(gov, ns.Principal("agent", "repo:x", agent="repo", domain_id=gov["finance"],
                                    rights=("read", "write", "manage")))
    assert lifted["namespaces"][gov["finance"]] == ["read", "write"]


def test_default_agent_is_bounded_by_owner_and_conversation_domain(gov):
    users = gov["users"]
    both = view(gov, ns.Principal("agent", "default", agent="default", user_id=users["both"]["id"],
                                  domain_id=gov["finance"]))
    assert both["namespaces"] == {gov["finance"]: ["read"], ns.PLATFORM: ["read"]}
    dev = view(gov, ns.Principal("agent", "default", agent="default", user_id=users["dev"]["id"],
                                 domain_id=gov["default"]))
    # The owner's manage right does not pass through the Agent.
    assert dev["namespaces"][gov["default"]] == ["read", "write"]
    outsider = view(gov, ns.Principal("agent", "default", agent="default", user_id=users["dev"]["id"],
                                      domain_id=gov["finance"]))
    assert gov["finance"] not in outsider["namespaces"]


def test_admin_agent_has_every_namespace_without_a_home(gov):
    admin = view(gov, ns.Principal("agent", "admin", agent="admin", user_id=gov["users"]["admin"]["id"]))
    assert admin["home"] is None
    assert set(admin["namespaces"]) == {gov["default"], gov["finance"], ns.PLATFORM}
    member = view(gov, ns.Principal("agent", "admin", agent="admin", user_id=gov["users"]["dev"]["id"]))
    assert member["namespaces"] == {}
    with pytest.raises(sdk.NamespaceDenied) as denied:
        sdk.resolve(admin, None, explicit=True)
    assert denied.value.code == "namespace_required"


def test_disabled_domain_turns_read_only_for_everyone(gov):
    gov["gov"].update_domain(gov["finance"], status="disabled")
    admin = view(gov, ns.Principal("user", gov["users"]["admin"]["id"]))
    assert admin["namespaces"][gov["finance"]] == ["read"]
    agent = view(gov, ns.Principal("agent", "repo:fin", agent="repo", domain_id=gov["finance"]))
    assert agent["namespaces"][gov["finance"]] == ["read"]


def test_policy_parsing_rejects_invalid_sections():
    assert ns.parse_policy(None).mode == "none"
    policy = ns.parse_policy({"mode": "per-domain", "tool_rights": {"post": "write"},
                              "permission_rights": {"write": ["board.write"]}, "sync": {"path": "/ns"}})
    assert policy.per_domain and policy.sync_path == "/ns" and policy.permission_rights["write"] == ("board.write",)
    for bad in ({"mode": "global"}, {"tool_rights": {"x": "delete"}}, {"permission_rights": {"read": ["a"]}},
                {"sync": {"path": "ns"}}, {"extra": 1}):
        with pytest.raises(ValueError):
            ns.parse_policy(bad)


def test_view_grant_verifies_with_the_public_key_only(gov, config):
    principal = ns.Principal("agent", "repo:fin", agent="repo", domain_id=gov["finance"])
    issued = view(gov, principal)
    token = ns.issue_view_grant(config, "info-board", principal, issued, expires=time.time() + 60)
    public = ns.public_key_file(config).read_bytes()
    claims = sdk.verify_grant(token, public, audience="info-board")
    assert claims["view"]["namespaces"] == issued["namespaces"] and claims["sub"]["id"] == "repo:fin"
    assert ns.is_view_grant(token)
    with pytest.raises(sdk.NamespaceDenied):
        sdk.verify_grant(token, public, audience="knowledge")
    header, payload, signature = token.split(".")
    forged = sdk._unb64(payload).replace(b'"read"', b'"manage"', 1)
    with pytest.raises(sdk.NamespaceDenied):
        sdk.verify_grant(".".join([header, ns._b64(forged), signature]), public)
    expired = ns.issue_view_grant(config, "info-board", principal, issued, expires=time.time() - 1)
    with pytest.raises(sdk.NamespaceDenied):
        sdk.verify_grant(expired, public)
    keys = ns.public_keys(config)["keys"]
    assert keys[0]["alg"] == "EdDSA" and "d" not in keys[0]


def test_sdk_resolves_codes_and_separates_404_from_403(gov):
    registry = ns.registry(gov["store"])
    agent = view(gov, ns.Principal("agent", "repo:fin", agent="repo", domain_id=gov["finance"], rights=("read",)))
    assert sdk.resolve(agent, None) == gov["finance"]
    assert sdk.resolve(agent, "finance", registry=registry) == gov["finance"]
    with pytest.raises(sdk.NamespaceDenied) as hidden:
        sdk.resolve(agent, "default", registry=registry)
    assert hidden.value.status == 404
    with pytest.raises(sdk.NamespaceDenied) as forbidden:
        sdk.require(agent, gov["finance"], "write")
    assert forbidden.value.status == 403
    reported = []
    shadow = sdk.Enforcer("shadow", on_shadow_deny=reported.append)
    assert shadow.require(agent, gov["finance"], "write", tool="post") is False
    assert reported == [{"namespace": gov["finance"], "right": "write", "code": "namespace_forbidden",
                         "tool": "post"}]
    with pytest.raises(sdk.NamespaceDenied):
        sdk.Enforcer("enforce").require(agent, gov["finance"], "write")


def test_introspection_follows_membership_and_turn_liveness(gov, config):
    users = gov["users"]
    principal = ns.Principal("agent", "default", agent="default", user_id=users["both"]["id"],
                             domain_id=gov["finance"])
    token = ns.issue_view_grant(config, "file-hub", principal, view(gov, principal), expires=time.time() + 60)
    live = ns.introspect(config, token, "file-hub")
    assert live["active"] and gov["finance"] in live["view"]["namespaces"]
    gov["gov"].remove_membership(users["both"]["id"], gov["finance"])
    after = ns.introspect(config, token, "file-hub")
    # The finance namespace is gone; platform read remains, so it narrows.
    assert after["active"] and gov["finance"] not in after["view"]["namespaces"]
    ended = ns.Principal("agent", "repo:x", agent="repo", turn_id="missing-turn")
    stale = ns.issue_view_grant(config, "file-hub", ended, view(gov, ended), expires=time.time() + 60)
    assert ns.introspect(config, stale, "file-hub") == {"active": False,
                                                       "reason": "owning conversation turn has ended"}
    assert ns.introspect(config, "not-a-token", "file-hub")["active"] is False


def test_enforcement_is_operator_configured(config):
    assert ns.enforcement(config, "file-hub") == "shadow"
    config.namespaces = {"enforce": ["file-hub"]}
    assert ns.enforcement(config, "file-hub") == "enforce" and ns.enforcement(config, "knowledge") == "shadow"
    config.namespaces = {"enforce": "all"}
    assert ns.enforcement(config, "knowledge") == "enforce"


def test_third_party_package_keeps_domains_apart_end_to_end(gov, config):
    """echo-panel (outside first_party) uses only the SDK, public key and push."""
    import asyncio
    import json

    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    from agent_base.config import PROJECT
    from agent_base.mcp_packages import Installations, load_package
    from agent_base.mcp_runtime import PackageRuntime

    config.namespaces = {"enforce": ["echo-panel"]}
    package = load_package(PROJECT / "examples" / "mcp-packages" / "echo_panel")
    Installations(config.data / "mcp").install(package)
    runtime = PackageRuntime(config, package)
    status = runtime.ensure()
    policy = ns.parse_policy(package.manifest["namespaces"])
    assert policy.per_domain and policy.sync_path == "/namespaces/sync"

    def grant(domain_id):
        principal = ns.Principal("agent", "repo:" + domain_id[:6], agent="repo", domain_id=domain_id)
        return ns.issue_view_grant(config, "echo-panel", principal,
                                   ns.view_for(gov["store"], principal, policy), expires=time.time() + 60)

    async def session(token, calls):
        async with httpx.AsyncClient(headers={"Authorization": "Bearer " + token}, trust_env=False) as client:
            async with streamable_http_client(status["endpoint"], http_client=client) as streams:
                async with ClientSession(streams[0], streams[1]) as connection:
                    await connection.initialize()
                    results = []
                    for name, arguments in calls:
                        result = await connection.call_tool(name, arguments)
                        results.append((result.isError, json.loads(result.content[0].text)))
                    return results

    try:
        assert ns.sync_state(config)["echo-panel"]["error"] is None
        finance = asyncio.run(session(grant(gov["finance"]), [
            ("panel_note_add", {"text": "财务便签"}),
            ("panel_note_add", {"text": "越界", "namespace": "default"})]))
        assert finance[0] == (False, finance[0][1]) and finance[0][1]["namespace_id"] == gov["finance"]
        assert finance[1][0] is True  # default is outside the finance view
        default = asyncio.run(session(grant(gov["default"]), [("panel_note_list", {})]))
        assert default[0][1]["items"] == []
    finally:
        runtime.stop()


def _grant_custom_permission(gov, user_id, domain_id, name="echo_panel.approve"):
    """Declare a package permission, wrap it in a role and grant it in one domain."""
    store = gov["store"]
    permission_id = uuid4().hex
    role_id = uuid4().hex
    with store.connection() as conn:
        conn.execute("INSERT INTO permissions(id,name) VALUES(?,?)", (permission_id, name))
        conn.execute("INSERT INTO roles(id,name) VALUES(?,?)", (role_id, "echo_approver"))
        conn.execute("INSERT INTO role_permissions(role_id,permission_id) VALUES(?,?)",
                     (role_id, permission_id))
    gov["gov"].grant_role(user_id, role_id, domain_id=domain_id)
    return permission_id


def test_custom_permissions_absent_keeps_view_unchanged(gov):
    users = gov["users"]
    plain = view(gov, ns.Principal("user", users["dev"]["id"]), ns.Policy(mode="per-domain"))
    assert "permissions" not in plain
    assert plain["namespaces"] == {gov["default"]: ["read"], ns.PLATFORM: ["read"]}


def test_custom_permission_reaches_member_view(gov):
    users = gov["users"]
    _grant_custom_permission(gov, users["both"]["id"], gov["finance"])
    policy = ns.Policy(mode="per-domain", custom=("echo_panel.approve",))
    result = view(gov, ns.Principal("user", users["both"]["id"], domain_id=gov["finance"]), policy)
    assert result["permissions"] == {gov["finance"]: ["echo_panel.approve"]}


def test_custom_permissions_never_reach_agents(gov):
    users = gov["users"]
    policy = ns.Policy(mode="per-domain", custom=("echo_panel.approve",))
    repo = view(gov, ns.Principal("agent", "repo:fin", agent="repo", domain_id=gov["finance"],
                                  rights=("read",)), policy)
    assert "permissions" not in repo
    default = view(gov, ns.Principal("agent", "default", agent="default",
                                     user_id=users["dev"]["id"], domain_id=gov["default"]), policy)
    assert "permissions" not in default


def test_custom_policy_parsing():
    declared = [{"name": "echo_panel.approve", "label": "审批", "grants": "manage"}]
    policy = ns.parse_policy({"mode": "per-domain",
                              "tool_rights": {"x_approve": "echo_panel.approve"}}, declared)
    assert "echo_panel.approve" in policy.permission_rights["manage"]
    with pytest.raises(ValueError):
        ns.parse_policy({"mode": "per-domain",
                         "tool_rights": {"x_approve": "echo_panel.approve"}}, [])
