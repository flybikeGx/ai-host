"""权限治理演示数据（可重复执行，幂等）。

这个模块同时被两条入口复用：

* ``scripts/seed_permission_demo.py``：把演示数据写入任意一个已有部署；
* ``scripts/serve_permission_demo.py``：起一个隔离的浏览器演示环境。

数据模型对应 ``docs/PermissionModelRedesign.md`` 的 v1 权限模型：

* 角色是全局模板：平台权限 + ``service`` / ``agent`` 组开关；
* 服务组是服务的集合，一个服务可以属于多个组，组可以跨域；
* 个人直授只做加法（用户 × 服务），角色已覆盖的服务不能再直授；
* 域只保留「组归属」和「用户成员关系」两个属性。

所有名字都使用中文/稳定英文 ID，方便演示时对照文档。
"""
from __future__ import annotations

from agent_base.governance import auth
from agent_base.governance.registry import ServiceRegistry
from agent_base.identity import Identity

DEMO_ADMIN_PASSWORD = "demo-admin-pw"
DEMO_USER_PASSWORD = "demo-pass-2026"
DEMO_EMAIL_DOMAIN = "permission-demo.invalid"

DOMAINS = [
    {"code": "default", "name": "默认域", "description": "总部与支付业务（内置）"},
    {"code": "data-platform", "name": "数据平台域", "description": "报表与数据服务"},
]

GROUPS = [
    {"name": "支付服务组", "kind": "service", "domain": "default", "description": "支付、退款、风控"},
    {"name": "报表服务组", "kind": "service", "domain": "data-platform", "description": "数据平台报表"},
    {"name": "跨域共享组", "kind": "service", "domain": None, "description": "所有域共享的基础设施"},
    {"name": "工单服务组", "kind": "service", "domain": "default", "description": "工单查询与创建"},
    {"name": "运维服务组", "kind": "service", "domain": "default", "description": "运维健康与重启"},
    {"name": "智能助手组", "kind": "agent", "domain": "default", "description": "Agent 资源分组示例"},
]

ROLES = [
    {
        "name": "支付运营",
        "description": "支付业务成员：任务/资源读写 + 支付服务组使用",
        "permissions": ["task.read", "task.write", "task.run", "resource.read", "file.read",
                        "agent.read", "agent.run"],
        "groups": ["支付服务组"],
    },
    {
        "name": "报表分析师",
        "description": "数据平台成员：只读任务/资源 + 报表组与跨域组",
        "permissions": ["task.read", "resource.read", "file.read", "agent.read", "agent.run"],
        "groups": ["报表服务组", "跨域共享组"],
    },
    {
        "name": "客服专员",
        "description": "客服成员：支付服务组使用，另按服务直授例外开通通知中心",
        "permissions": ["task.read", "file.read", "agent.read"],
        "groups": ["支付服务组", "工单服务组"],
    },
]

SERVICES = [
    {"name": "pay-gateway", "domain": "default", "groups": ["支付服务组"],
     "endpoint": "https://pay-gateway.example.invalid/mcp", "description": "支付网关（演示）"},
    {"name": "refund-center", "domain": "default", "groups": ["支付服务组"],
     "endpoint": "https://refund-center.example.invalid/mcp", "description": "退款中心（演示）"},
    {"name": "risk-scan", "domain": "default", "groups": ["支付服务组"],
     "endpoint": "https://risk-scan.example.invalid/mcp", "description": "风控扫描（演示）"},
    {"name": "notify-hub", "domain": "default", "groups": [],
     "endpoint": "https://notify-hub.example.invalid/mcp", "description": "通知中心（未分组，直授例外用）"},
    {"name": "shared-vault", "domain": "default", "groups": ["跨域共享组"],
     "endpoint": "https://shared-vault.example.invalid/mcp", "description": "密钥托管（跨域共享）"},
    {"name": "legacy-billing", "domain": "default", "groups": [],
     "endpoint": "https://legacy-billing.example.invalid/mcp", "description": "旧计费（修改/迁移演示用）"},
    {"name": "report-sql", "domain": "data-platform", "groups": ["报表服务组"],
     "endpoint": "https://report-sql.example.invalid/mcp", "description": "报表查询（演示）"},
    {"name": "report-export", "domain": "data-platform", "groups": ["报表服务组"],
     "endpoint": "https://report-export.example.invalid/mcp", "description": "报表导出（演示）"},
]

USERS = [
    {"username": "zhangwei", "display_name": "张伟", "domain": "default",
     "roles": ["支付运营"], "note": "支付运营，组覆盖=支付服务组"},
    {"username": "liuyang", "display_name": "刘洋", "domain": "data-platform",
     "roles": ["报表分析师"], "note": "数据平台分析师，组覆盖=报表组+跨域组"},
    {"username": "wangfang", "display_name": "王芳", "domain": "default",
     "roles": ["客服专员"], "note": "客服，另有 notify-hub 的服务直授"},
    {"username": "chenjing", "display_name": "陈静", "domain": "default",
     "roles": ["auditor"], "note": "内置审计员，无组覆盖，域内全量只读"},
    {"username": "zhaolei", "display_name": "赵磊", "domain": "default",
     "roles": ["domain_admin"], "scope_roles": True,
     "note": "默认域管理员，角色授权限定在本域"},
    {"username": "svc-ticket-bot", "display_name": "工单服务账号", "domain": "default",
     "roles": ["service_runner"], "user_type": "service", "note": "服务账号，仅 API key 登录"},
]

# 本地 mock 业务：serve_permission_demo.py 启动后注册，endpoint 由运行时端口注入。
MOCK_SERVICES = [
    {"name": "ticket-mock", "domain": "default", "groups": ["工单服务组"],
     "description": "工单中心（本地 mock）",
     "tools": [
         {"name": "ticket_search", "description": "按关键词/状态查询工单"},
         {"name": "ticket_create", "description": "创建一张工单"},
     ]},
    {"name": "report-mock", "domain": "data-platform", "groups": ["报表服务组"],
     "description": "报表服务（本地 mock）",
     "tools": [
         {"name": "report_query", "description": "按指标和周期查询报表"},
         {"name": "report_export", "description": "导出报表"},
     ]},
    {"name": "ops-mock", "domain": "default", "groups": ["运维服务组"],
     "description": "运维操作（本地 mock）",
     "tools": [
         {"name": "ops_health", "description": "查看服务健康状态"},
         {"name": "ops_restart", "description": "重启一个服务"},
     ]},
]


# 用户 × 服务 的个人直授（只有未分组的服务可以直授）。
DIRECT_GRANTS = [
    {"username": "wangfang", "service": "notify-hub"},
]

# SSO 部门 → 角色映射（仅首次建号消费）。
IDP_MAPPINGS = [
    {"department": "支付部", "role": "支付运营"},
    {"department": "数据平台部", "role": "报表分析师"},
]

# 服务修改演示：把旧计费改名、挂到支付组。
SERVICE_UPDATE_DEMO = {
    "name": "legacy-billing",
    "new_name": "billing-v2",
    "new_description": "旧计费已迁移到 billing-v2（修改演示）",
    "new_groups": ["支付服务组"],
}


def _get_domain(gov, code):
    for domain in gov.list_domains():
        if domain["code"] == code:
            return domain
    return gov.create_domain(code, next(d["name"] for d in DOMAINS if d["code"] == code),
                             next(d["description"] for d in DOMAINS if d["code"] == code))


def _get_group(gov, name):
    for group in gov.list_groups():
        if group["name"] == name:
            return group
    spec = next(item for item in GROUPS if item["name"] == name)
    domain = _get_domain(gov, spec["domain"]) if spec["domain"] else None
    return gov.create_group(domain["id"] if domain else None, spec["kind"], name, spec["description"])


def _get_role(gov, name):
    try:
        return gov.store.get_role_by_name(name)
    except ValueError:
        return None


def _get_user(gov, username):
    return gov.store.get_user_by_username(username)


def _ensure_role(gov, spec):
    existing = _get_role(gov, spec["name"])
    group_ids = [_get_group(gov, name)["id"] for name in spec["groups"]]
    if existing is None:
        return gov.create_role(spec["name"], description=spec["description"],
                               permissions=spec["permissions"], group_ids=group_ids)
    if existing["is_builtin"]:
        return existing
    return gov.update_role(existing["id"], description=spec["description"],
                           permissions=spec["permissions"], group_ids=group_ids)


def _ensure_user(gov, spec, password):
    user = _get_user(gov, spec["username"])
    domain = _get_domain(gov, spec["domain"])
    email = f"{spec['username']}@{DEMO_EMAIL_DOMAIN}"
    if user is None:
        user = gov.create_user(
            spec["username"],
            password=password if spec.get("user_type", "person") == "person" else None,
            display_name=spec["display_name"],
            email=email,
            user_type=spec.get("user_type", "person"),
            home_domain_id=domain["id"],
        )
        api_key = user.get("api_key")
    else:
        # 演示脚本会重置密码，绝不能误伤真实账号：只接管自己建过的账号。
        if (user.get("email") or "").lower() != email:
            raise ValueError(
                f"账号 {spec['username']} 已存在且不是本脚本创建的演示账号"
                f"（email={user.get('email')!r}）；为避免覆盖真实账号，已停止。")
        fields = {"display_name": spec["display_name"], "status": "active",
                  "email": email, "home_domain_id": domain["id"]}
        if spec.get("user_type", "person") == "person":
            fields["password_hash"] = auth.hash_password(password)
        user = gov.update_user(user["id"], **fields)
        api_key = None
    gov.set_user_domains(user["id"], [domain["id"]])
    role_ids = [(_get_role(gov, name) or gov.store.get_role_by_name(name))["id"]
                for name in spec["roles"]]
    if spec.get("scope_roles"):
        desired = {(role_id, domain["id"]) for role_id in role_ids}
        current = {(grant["role_id"], grant["domain_id"])
                   for grant in gov.store.list_user_roles(user["id"])}
        if current != desired:
            for grant in gov.store.list_user_roles(user["id"]):
                gov.revoke_role(grant["id"], actor="demo-seed")
            for role_id in role_ids:
                gov.grant_role(user["id"], role_id, domain_id=domain["id"], actor="demo-seed")
    else:
        gov.set_user_roles(user["id"], role_ids, actor="demo-seed")
    return {**user, "api_key": api_key} if api_key else user


def _ensure_service(gov, registry, spec):
    domain = _get_domain(gov, spec["domain"])
    group_ids = [_get_group(gov, name)["id"] for name in spec["groups"]]
    existing = gov.store.get_service_by_name(domain["id"], spec["name"])
    if existing is not None and ".example.invalid/" not in (existing.get("endpoint") or ""):
        raise ValueError(
            f"服务 {spec['name']} 已存在且不是演示服务"
            f"（endpoint={existing.get('endpoint')!r}）；为避免改到真实服务，已停止。")
    if existing is None:
        return registry.register(
            domain["id"], spec["name"], "remote", spec["endpoint"],
            group_ids=group_ids, description=spec["description"], actor="demo-seed")
    return registry.update(
        existing["id"], name=spec["name"], endpoint=spec["endpoint"],
        description=spec["description"], group_ids=group_ids, status="active",
        actor="demo-seed")


def _ensure_direct_grants(gov):
    for username, services in _direct_by_user(gov).items():
        user = _get_user(gov, username)
        if user is None:
            continue
        gov.set_user_service_access(user["id"], [s["id"] for s in services], actor="demo-seed")


def _direct_by_user(gov):
    result = {}
    for item in DIRECT_GRANTS:
        for domain in gov.list_domains():
            service = gov.store.get_service_by_name(domain["id"], item["service"])
            if service:
                result.setdefault(item["username"], []).append(service)
                break
    return result


def build_identity(gov, user):
    """按用户当前授权构造一个只读 Identity，用来计算「实际能看到哪些服务」。"""
    memberships = [row["domain_id"] for row in gov.store.list_memberships(user["id"])]
    current = user.get("home_domain_id") or (memberships[0] if memberships else None)
    permissions = frozenset(gov.effective_permissions(user["id"], current))
    return Identity(
        user["id"], user["username"], user["user_type"], False,
        user.get("home_domain_id"), frozenset(memberships), current, permissions, "demo",
    )


def visibility(gov):
    """返回 ``{username: [可见服务名]}``，用于文档中的效果矩阵。"""
    registry = ServiceRegistry(gov.store)
    result = {}
    for spec in USERS:
        user = _get_user(gov, spec["username"])
        if user is None or user["user_type"] == "service":
            result[spec["username"]] = []
            continue
        result[spec["username"]] = sorted(
            service["name"] for service in registry.visible(build_identity(gov, user)))
    return result


def ensure_demo(gov, *, password: str = DEMO_USER_PASSWORD) -> dict:
    """创建/校准全部演示数据。返回可用于文档/JSON 的摘要。"""
    domains = {spec["code"]: _get_domain(gov, spec["code"]) for spec in DOMAINS}
    groups = {spec["name"]: _get_group(gov, spec["name"]) for spec in GROUPS}
    roles = {spec["name"]: _ensure_role(gov, spec) for spec in ROLES}

    registry = ServiceRegistry(gov.store)
    services = {}
    for spec in SERVICES:
        services[spec["name"]] = _ensure_service(gov, registry, spec)

    users = {}
    for spec in USERS:
        users[spec["username"]] = _ensure_user(gov, spec, password)

    _ensure_direct_grants(gov)

    for mapping in IDP_MAPPINGS:
        existing = [item for item in gov.store.list_idp_group_mappings()
                    if item["claim"] == "department" and item["match"] == mapping["department"]]
        if not existing:
            gov.store.create_idp_group_mapping("department", mapping["department"],
                                               roles[mapping["role"]]["id"])

    summary = {
        "admin": {"username": "admin", "password": DEMO_ADMIN_PASSWORD},
        "password": password,
        "domains": [{"code": spec["code"], "name": spec["name"],
                     "id": domains[spec["code"]]["id"]} for spec in DOMAINS],
        "groups": [{"name": name, "kind": group["kind"],
                    "domain": next((code for code, d in domains.items()
                                    if d["id"] == group["domain_id"]), None),
                    "id": group["id"]}
                   for name, group in groups.items()],
        "roles": [{"name": name, "description": role["description"],
                   "permissions": sorted(role["permissions"]),
                   "groups": [gname for gname, group in groups.items()
                              if group["id"] in role["group_ids"]],
                   "id": role["id"]} for name, role in roles.items()],
        "services": [{"name": spec["name"], "domain": spec["domain"],
                      "groups": spec["groups"], "description": spec["description"],
                      "id": services[spec["name"]]["id"]} for spec in SERVICES],
        "users": [{"username": spec["username"], "display_name": spec["display_name"],
                   "domain": spec["domain"], "roles": spec["roles"],
                   "user_type": spec.get("user_type", "person"),
                   "note": spec["note"], "id": users[spec["username"]]["id"]}
                  for spec in USERS],
        "direct": [{"user": item["username"], "service": item["service"]}
                   for item in DIRECT_GRANTS],
        "idp_mappings": [{"department": item["department"], "role": item["role"]}
                         for item in IDP_MAPPINGS],
        "visibility": visibility(gov),
    }
    return summary


def ensure_mock_services(gov, endpoints: dict[str, str]) -> list[dict]:
    """把本地 mock 业务注册为治理服务；endpoints = {name: url}。"""
    registry = ServiceRegistry(gov.store)
    rows = []
    for spec in MOCK_SERVICES:
        endpoint = endpoints.get(spec["name"])
        if not endpoint:
            continue
        domain = _get_domain(gov, spec["domain"])
        group_ids = [_get_group(gov, name)["id"] for name in spec["groups"]]
        service = gov.store.get_service_by_name(domain["id"], spec["name"])
        if service is None:
            service = registry.register(domain["id"], spec["name"], "remote", endpoint,
                                        group_ids=group_ids, description=spec["description"],
                                        actor="demo-mock")
        else:
            service = registry.update(service["id"], endpoint=endpoint,
                                      description=spec["description"],
                                      group_ids=group_ids, status="active", actor="demo-mock")
        registry.set_tools(service["id"], spec["tools"], actor="demo-mock")
        rows.append({"name": spec["name"], "endpoint": endpoint, "group_ids": group_ids,
                     "tools": [tool["name"] for tool in spec["tools"]]})
    return rows


def apply_service_update_demo(gov) -> dict:
    """演示「修改服务」：改名、改说明、加入支付服务组。"""
    spec = SERVICE_UPDATE_DEMO
    domain = _get_domain(gov, "default")
    service = gov.store.get_service_by_name(domain["id"], spec["name"])
    if service is None:
        return {"skipped": True, "reason": "legacy-billing 不存在（可能已被重命名）"}
    group = _get_group(gov, spec["new_groups"][0])
    updated = ServiceRegistry(gov.store).update(
        service["id"], name=spec["new_name"], description=spec["new_description"],
        group_ids=[group["id"]], actor="demo-seed")
    return {"service_id": updated["id"], "name": updated["name"],
            "description": updated["description"], "group_ids": updated["group_ids"]}
