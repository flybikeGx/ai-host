"""治理面 HTTP API：``/api/v1``，签名 Bearer 或同源浏览器会话 + 权限校验。

独立于既有单用户 ``/api/*``（后者仍用 AGENT_BASE_WEB_TOKEN 的 Bearer token）。
本模块只挂路由，不新建 FastAPI 实例；鉴权为签名的 ``control.secret`` JWT，权限以
``Governance.authorize`` 数据库求值为准（GOVERNANCE_DESIGN.md §4.1）。
"""
from __future__ import annotations

import logging

from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from ..identity import Identity, IdentityError, get_identity, get_bearer_identity, is_platform_admin
from .gateway import Gateway
from .rbac import ResourceAccess
from .registry import ServiceRegistry
from .service import Governance, InheritedGrantError


class LoginInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str
    password: str


class ApiKeyInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str


class DomainInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: str
    name: str
    description: str = ""
    max_agents: int = Field(default=2, ge=1, le=64)
    storage_quota_mb: int = Field(default=0, ge=0)


class UserInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str
    password: str | None = None
    display_name: str = ""
    email: str | None = None
    user_type: str = "person"
    home_domain_id: str | None = None


class RoleInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    description: str = ""
    permissions: list[str] = Field(default_factory=list)
    group_ids: list[str] = Field(default_factory=list)


class UserRolesInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role_ids: list[str]
    expected: list[str] | None = None


class UserDomainsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    domain_ids: list[str]
    expected: list[str] | None = None


class IdpMappingInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    claim: str = "department"
    match: str
    role_id: str


class UserServicePermissionsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    service_ids: list[str]
    expected: list[str] | None = None


class RoleExpected(BaseModel):
    model_config = ConfigDict(extra="forbid")
    permissions: list[str] = Field(default_factory=list)
    group_ids: list[str] = Field(default_factory=list)


class RoleUpdateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    description: str | None = None
    permissions: list[str] | None = None
    group_ids: list[str] | None = None
    expected: RoleExpected | None = None


class GroupInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    domain_id: str | None = None  # None = 跨域分组，仅 platform_admin 可建
    kind: str = "service"
    name: str
    description: str = ""


class GroupUpdateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = None
    description: str | None = None


class MembershipInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: str
    domain_id: str


class RoleGrantInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: str
    role_id: str
    domain_id: str | None = None
    group_id: str | None = None


class PermissionGrantInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: str
    permission: str
    effect: str = "allow"
    domain_id: str | None = None
    group_id: str | None = None


class ServiceInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    domain_id: str
    name: str
    transport: str = "remote"
    endpoint: str | dict | None = None
    group_id: str | None = None
    group_ids: list[str] = Field(default_factory=list)
    credential_ref: str | None = None
    description: str = ""


class ServiceToolsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tools: list[dict] = Field(default_factory=list)


class GatewayCallInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    service_id: str
    tool: str
    arguments: dict = Field(default_factory=dict)


def _sync_package_permissions(config, store) -> dict:
    """登记 MCP 包声明的自定义权限，并返回 ``name -> 包信息`` 映射供权限列表富化。

    包加载/注册的任何失败都不得影响治理面：整体 try/except 后返回空映射。
    """
    info: dict = {}
    try:
        from ..mcp_packages import default_registry

        registry = default_registry(config.data)
        for package in registry.packages.values():
            installed = registry.installation(package).installed
            for item in package.custom_permissions:
                info.setdefault(item["name"], {
                    "package_id": package.id,
                    "package_title": package.title,
                    "installed": installed,
                })
            if installed and package.custom_permissions:
                try:
                    store.register_package_permissions(package.id, package.custom_permissions)
                except ValueError:
                    logging.getLogger(__name__).exception("package permissions %s", package.id)
    except Exception:
        logging.getLogger(__name__).exception("package permissions sync failed")
        return {}
    return info


def register(app: FastAPI, config):
    gov = Governance(config)
    try:
        _sync_package_permissions(config, gov.store)
    except Exception:
        logging.getLogger(__name__).exception("package permissions sync failed")
    registry = ServiceRegistry(gov.store,
                               allowed_credential_env=getattr(config, "service_credentials", frozenset()))
    gateway = Gateway(gov, registry)
    app.state.governance = gov
    app.state.registry = registry
    app.state.gateway = gateway
    gov.bootstrap()

    def current_user(request: Request, identity: Identity = Depends(get_identity)) -> dict:
        # Adapter for existing governance audit/actor contracts. No credential
        # claims are trusted here; identity has already re-read the user.
        return {"sub": identity.user_id, "jti": request.state.identity_trace_id}

    def permission(perm: str):
        def dep(identity: Identity = Depends(get_identity),
                payload: dict = Depends(current_user)) -> dict:
            if not identity.can(perm):
                raise IdentityError(403, "permission_denied", f"缺少权限：{perm}")
            return payload
        return dep

    def actor(payload: dict = Depends(current_user)) -> str:
        return payload["sub"]

    @app.post("/api/v1/auth/login")
    def login(body: LoginInput):
        try:
            return gov.login(body.username, body.password)
        except ValueError as error:
            raise HTTPException(401, str(error))

    @app.post("/api/v1/auth/api-key")
    def login_api_key(body: ApiKeyInput):
        try:
            return gov.login_with_api_key(body.key)
        except ValueError as error:
            raise HTTPException(401, str(error))

    @app.post("/api/v1/auth/refresh")
    def refresh(identity: Identity = Depends(get_bearer_identity)):
        return gov._issue_session(gov.store.get_user(identity.user_id), ttl=1200)

    @app.get("/api/v1/me")
    def me(identity: Identity = Depends(get_identity)):
        user = gov.principal(identity.user_id) if identity.user_id else {
            "id": None, "username": None, "user_type": "bootstrap", "roles": []}
        memberships = {m["domain_id"]: m for m in user.get("domains", [])}
        user["platform_admin"] = identity.platform_admin
        user["home_domain_id"] = identity.home_domain_id
        groups = gov.list_groups()
        services = gov.store.list_services()
        group_permissions = identity.group_permissions or {}
        service_permissions = identity.service_permissions or {}
        domain_view = []
        for domain in gov.list_domains():
            if domain["id"] not in identity.domains:
                continue
            if identity.is_bootstrap:
                permissions = set(identity.permissions)
            else:
                permissions = set(gov.effective_permissions(identity.user_id, domain["id"]))
                # 聚合组内权限（跨域组算进所有成员域）与服务直授，供前端按钮显隐使用。
                for group in groups:
                    if group["domain_id"] in (None, domain["id"]):
                        permissions |= set(group_permissions.get(group["id"], ()))
                for service in services:
                    if service["domain_id"] == domain["id"]:
                        permissions |= set(service_permissions.get(service["id"], ()))
            domain_view.append({**domain, "joined_at": 0.0, **memberships.get(domain["id"], {}),
                                "permissions": sorted(permissions)})
        user["domains"] = domain_view
        user["effective_permissions"] = sorted(identity.permissions) if identity.is_bootstrap else gov.effective_permissions(identity.user_id, None)
        user["group_permissions"] = {group_id: sorted(names)
                                     for group_id, names in (identity.group_permissions or {}).items()}
        user["service_permissions"] = {service_id: sorted(names)
                                       for service_id, names in (identity.service_permissions or {}).items()}
        user["group_coverage"] = {kind: sorted(ids)
                                  for kind, ids in (identity.group_coverage or {}).items()}
        from ..unified_services import unified_services_enabled
        user["unified_services"] = unified_services_enabled()
        return user

    @app.get("/api/v1/permissions")
    def list_permissions(_: dict = Depends(current_user)):
        info = _sync_package_permissions(config, gov.store)
        rows = gov.list_permissions()
        return [{**row,
                 "label": row.get("label") or "",
                 "source": row.get("source") or "builtin",
                 "description": row.get("description") or "",
                 "package_id": info.get(row["name"], {}).get("package_id"),
                 "package_title": info.get(row["name"], {}).get("package_title"),
                 "installed": info.get(row["name"], {}).get(
                     "installed", (row.get("source") or "builtin") == "builtin")}
                for row in rows]

    @app.get("/api/v1/domains")
    def list_domains(_: dict = Depends(current_user)):
        return gov.list_domains()

    @app.post("/api/v1/domains", status_code=201)
    def create_domain(body: DomainInput, payload: dict = Depends(permission("domain.manage")), who: str = Depends(actor)):
        return gov.create_domain(body.code, body.name, body.description,
                                 max_agents=body.max_agents, storage_quota_mb=body.storage_quota_mb,
                                 actor=who, trace_id=payload.get("jti"))

    @app.patch("/api/v1/domains/{domain_id}")
    def update_domain(domain_id: str, body: dict, payload: dict = Depends(permission("domain.manage")),
                      who: str = Depends(actor)):
        allowed = {"name", "description", "status", "max_agents", "storage_quota_mb"}
        return gov.update_domain(domain_id, actor=who, trace_id=payload.get("jti"),
                                 **{k: body[k] for k in allowed if k in body})

    @app.get("/api/v1/users")
    def list_users(limit: int = 50, offset: int = 0, q: str = "",
                   domain_id: str | None = None, role_id: str | None = None,
                   payload: dict = Depends(permission("user.manage")),
                   identity: Identity = Depends(get_identity)):
        domain_ids = None
        if not platform_like(identity):
            if domain_id is not None and domain_id not in identity.domains:
                raise IdentityError(403, "domain_forbidden", "只能查看自己所在域的用户")
            domain_ids = sorted(identity.domains)
        return gov.list_users_page(limit=max(1, min(limit, 200)), offset=max(0, offset),
                                   q=q, domain_id=domain_id, role_id=role_id,
                                   domain_ids=domain_ids)

    @app.post("/api/v1/users", status_code=201)
    def create_user(body: UserInput, payload: dict = Depends(permission("user.manage")),
                    who: str = Depends(actor), identity: Identity = Depends(get_identity)):
        home_domain_id = body.home_domain_id
        if not platform_like(identity):
            home_domain_id = require_domain_input(identity, home_domain_id)
        return gov.create_user(body.username, password=body.password, display_name=body.display_name,
                               email=body.email, user_type=body.user_type, home_domain_id=home_domain_id,
                               actor=who, trace_id=payload.get("jti"))

    @app.patch("/api/v1/users/{user_id}")
    def update_user(user_id: str, body: dict, payload: dict = Depends(permission("user.manage")),
                    who: str = Depends(actor), identity: Identity = Depends(get_identity)):
        require_not_platform_admin(user_id)
        require_user_scope(identity, user_id)
        allowed = {"display_name", "status", "email", "home_domain_id"}
        fields = {k: body[k] for k in allowed if k in body}
        if "home_domain_id" in fields and fields["home_domain_id"] is not None \
                and not platform_like(identity):
            require_domain_scope(identity, fields["home_domain_id"])
        return gov.update_user(user_id, actor=who, trace_id=payload.get("jti"), **fields)

    @app.put("/api/v1/users/{user_id}/roles")
    def set_user_roles(user_id: str, body: UserRolesInput,
                       payload: dict = Depends(permission("role.manage")),
                       who: str = Depends(actor), identity: Identity = Depends(get_identity)):
        try:
            gov.store.get_user(user_id)
        except ValueError:
            raise HTTPException(404, "用户不存在")
        require_not_platform_admin(user_id)
        require_self_edit_forbidden(identity, user_id)
        require_user_scope(identity, user_id)
        # 乐观锁只对账手工授权；基线 viewer 与 IdP 映射角色由系统维护，不参与手工编辑。
        current = sorted({grant["role_id"] for grant in gov.store.list_user_roles(user_id)
                          if grant.get("source") == "manual"})
        if body.expected is not None and current != sorted(body.expected):
            raise IdentityError(409, "stale_write", "该用户的角色已被他人修改，请刷新后重试")
        for role_id in set(current) | set(body.role_ids):
            require_admin_role_authority(identity, role_id)
        for role_id in body.role_ids:
            require_role_group_scope(identity, role_id)
        return gov.set_user_roles(user_id, body.role_ids, actor=who,
                                  trace_id=payload.get("jti"))

    @app.post("/api/v1/users/{user_id}/refresh-department")
    def refresh_user_department(user_id: str, payload: dict = Depends(permission("role.manage")),
                                who: str = Depends(actor), identity: Identity = Depends(get_identity)):
        """重新查询成员的部门（ADO/LDAP/Mock）并刷新其部门映射权限。"""
        try:
            gov.store.get_user(user_id)
        except ValueError:
            raise HTTPException(404, "用户不存在")
        require_not_platform_admin(user_id)
        require_self_edit_forbidden(identity, user_id)
        require_user_scope(identity, user_id)
        from ..sso.directory import select_directory
        directory = select_directory(gov.config.ldap)
        try:
            return gov.refresh_user_department(user_id, directory, actor=who,
                                               trace_id=payload.get("jti"))
        except ValueError as error:
            raise HTTPException(400, str(error))

    @app.post("/api/v1/users/refresh-departments")
    def refresh_all_departments(payload: dict = Depends(current_user),
                                who: str = Depends(actor), identity: Identity = Depends(get_identity)):
        """批量重新查询所有 OSS 用户的部门并刷新其部门映射权限（仅平台管理员）。"""
        require_platform_admin(identity)
        from ..sso.directory import select_directory
        directory = select_directory(gov.config.ldap)
        return gov.refresh_all_departments(directory, actor=who, trace_id=payload.get("jti"))

    @app.get("/api/v1/service-access")
    def list_service_access(limit: int = 20, offset: int = 0, q: str = "",
                            _: dict = Depends(permission("role.manage")),
                            identity: Identity = Depends(get_identity)):
        page = gov.list_users_page(limit=max(1, min(limit, 100)), offset=max(0, offset), q=q,
                                   domain_ids=None if platform_like(identity)
                                   else sorted(identity.domains))
        services = [{key: service[key] for key in ("id", "name", "group_id", "domain_id")}
                    for service in gov.store.list_services()
                    if platform_like(identity) or service["domain_id"] in identity.domains]
        items = [{"user": user, "states": gov.service_access_states(user["id"])}
                 for user in page["items"]]
        return {"items": items, "services": services, "total": page["total"],
                "limit": page["limit"], "offset": page["offset"]}

    @app.put("/api/v1/users/{user_id}/service-permissions")
    def set_user_service_permissions(user_id: str, body: UserServicePermissionsInput,
                                     payload: dict = Depends(permission("role.manage")),
                                     who: str = Depends(actor),
                                     identity: Identity = Depends(get_identity)):
        try:
            gov.store.get_user(user_id)
        except ValueError:
            raise HTTPException(404, "用户不存在")
        require_not_platform_admin(user_id)
        require_self_edit_forbidden(identity, user_id)
        require_user_scope(identity, user_id)
        current = sorted(state["service_id"] for state in gov.service_access_states(user_id)
                         if state["direct"])
        if body.expected is not None and current != sorted(body.expected):
            raise IdentityError(409, "stale_write", "该用户的直授权限已被他人修改，请刷新后重试")
        try:
            return gov.set_user_service_access(user_id, body.service_ids, actor=who,
                                               trace_id=payload.get("jti"))
        except InheritedGrantError as error:
            raise IdentityError(409, "inherited_grant", str(error))
        except ValueError as error:
            raise HTTPException(400, str(error))

    @app.put("/api/v1/users/{user_id}/domains")
    def set_user_domains(user_id: str, body: UserDomainsInput,
                         payload: dict = Depends(permission("user.manage")),
                         who: str = Depends(actor), identity: Identity = Depends(get_identity)):
        try:
            gov.store.get_user(user_id)
        except ValueError:
            raise HTTPException(404, "用户不存在")
        require_not_platform_admin(user_id)
        require_self_edit_forbidden(identity, user_id)
        require_user_scope(identity, user_id)
        if not platform_like(identity):
            outside = set(body.domain_ids) - set(identity.domains)
            if outside:
                raise IdentityError(403, "domain_forbidden", "只能管理自己所在域")
        current = sorted({row["domain_id"] for row in gov.store.list_memberships(user_id)})
        if body.expected is not None and current != sorted(body.expected):
            raise IdentityError(409, "stale_write", "该用户的域成员已被他人修改，请刷新后重试")
        return gov.set_user_domains(user_id, body.domain_ids, actor=who,
                                    trace_id=payload.get("jti"))

    @app.get("/api/v1/roles")
    def list_roles(_: dict = Depends(current_user)):
        return gov.list_roles()

    @app.post("/api/v1/roles", status_code=201)
    def create_role(body: RoleInput, payload: dict = Depends(permission("role.manage")),
                    who: str = Depends(actor), identity: Identity = Depends(get_identity)):
        require_admin_permissions_authority(identity, body.permissions)
        require_group_ids_scope(identity, body.group_ids)
        try:
            return gov.create_role(body.name, description=body.description, permissions=body.permissions,
                                   group_ids=body.group_ids, actor=who, trace_id=payload.get("jti"))
        except ValueError as error:
            raise HTTPException(400, str(error))

    @app.patch("/api/v1/roles/{role_id}")
    def update_role(role_id: str, body: RoleUpdateInput,
                    payload: dict = Depends(permission("role.manage")),
                    who: str = Depends(actor), identity: Identity = Depends(get_identity)):
        require_admin_role_authority(identity, role_id)
        try:
            current = gov.store.get_role(role_id)
        except ValueError:
            raise HTTPException(404, "角色不存在")
        if body.permissions is not None:
            require_admin_permissions_authority(identity, body.permissions)
        if body.group_ids is not None:
            require_group_ids_scope(identity, body.group_ids)
        if body.expected is not None:
            changed = (sorted(current["permissions"]) != sorted(body.expected.permissions)
                       or sorted(current["group_ids"]) != sorted(body.expected.group_ids))
            if changed:
                raise IdentityError(409, "stale_write", "角色已被他人修改，请刷新后重试")
        fields = {name: value for name in ("description", "permissions", "group_ids")
                  if (value := getattr(body, name)) is not None}
        if not fields:
            return current
        try:
            return gov.update_role(role_id, actor=who, trace_id=payload.get("jti"), **fields)
        except ValueError as error:
            raise HTTPException(400, str(error))

    @app.delete("/api/v1/roles/{role_id}")
    def delete_role(role_id: str, payload: dict = Depends(permission("role.manage")),
                    who: str = Depends(actor), identity: Identity = Depends(get_identity)):
        require_admin_role_authority(identity, role_id)
        try:
            current = gov.store.get_role(role_id)
        except ValueError:
            raise HTTPException(404, "角色不存在")
        if current["is_builtin"]:
            raise IdentityError(400, "builtin_role", "内置角色不可删除")
        usage = gov.store.role_usage(role_id)
        if usage["users"] or usage["mappings"]:
            raise IdentityError(409, "role_in_use",
                                f"角色仍被引用（用户 {usage['users']} / SSO 映射 {usage['mappings']}），不能删除")
        try:
            return gov.delete_role(role_id, actor=who, trace_id=payload.get("jti"))
        except ValueError as error:
            raise HTTPException(400, str(error))

    def require_group_scope(identity: Identity, domain_id: str | None):
        """分组的域作用域下探：跨域分组仅平台管理员；域内分组须在自己可域内。"""
        if identity.platform_admin or identity.is_bootstrap:
            return
        if domain_id is None:
            raise IdentityError(403, "permission_denied", "只有平台管理员可以管理跨域分组")
        if domain_id not in identity.domains:
            raise IdentityError(403, "domain_forbidden", "只能管理自己所在域的分组")

    def require_domain_scope(identity: Identity, domain_id: str | None):
        """服务的域作用域下探：仅平台管理员/bootstrap 可跨域写，域管理员只在自己可域内。"""
        if identity.platform_admin or identity.is_bootstrap:
            return
        if domain_id is None or domain_id not in identity.domains:
            raise IdentityError(403, "domain_forbidden", "只能管理自己所在域的服务")

    def scoped_service(service_id: str, identity: Identity, *, permission: str = "service.read",
                       write: bool = False) -> dict:
        """单服务守卫：权限按「角色组内权限 ∪ 个人直授 ∪ 全局」求值，写额外校验域作用域。"""
        if identity.user_type == "service":
            raise IdentityError(403, "service_account_forbidden",
                                "服务账号不能浏览或管理服务目录")
        try:
            service = gov.store.get_service(service_id)
        except ValueError:
            raise HTTPException(404, "服务不存在")
        if write:
            require_domain_scope(identity, service["domain_id"])
        access = ResourceAccess(gov.store, identity, kind="service")
        if not access.can(permission, service):
            raise HTTPException(403, "服务不可见" if permission == "service.read"
                                else f"缺少权限：{permission}")
        return service

    @app.get("/api/v1/groups")
    def list_groups(domain_id: str | None = None, request: Request = None,
                    _: dict = Depends(current_user)):
        groups = gov.list_groups(domain_id)
        counts: dict[str, int] = {}
        for service in gov.store.list_services():
            for group_id in service.get("group_ids") or ([service["group_id"]] if service.get("group_id") else []):
                counts[group_id] = counts.get(group_id, 0) + 1
        for item in gov.store.deployment_groups():
            counts[item["group_id"]] = counts.get(item["group_id"], 0) + 1
        if request is not None:
            for agent in request.app.state.repositories.list():
                if agent.get("group_id"):
                    counts[agent["group_id"]] = counts.get(agent["group_id"], 0) + 1
        for group in groups:
            group["member_count"] = counts.get(group["id"], 0)
        return groups

    @app.post("/api/v1/groups", status_code=201)
    def create_group(body: GroupInput, payload: dict = Depends(permission("service.manage")),
                     who: str = Depends(actor), identity: Identity = Depends(get_identity)):
        require_group_scope(identity, body.domain_id)
        return gov.create_group(body.domain_id, body.kind, body.name, body.description,
                                actor=who, trace_id=payload.get("jti"))

    @app.get("/api/v1/users/{user_id}/groups")
    def list_user_groups(user_id: str, kind: str | None = None,
                         payload: dict = Depends(permission("user.manage")),
                         identity: Identity = Depends(get_identity)):
        gov.store.get_user(user_id)
        require_user_scope(identity, user_id)
        return gov.list_user_groups(user_id, kind)

    def scoped_group(group_id: str, identity: Identity) -> dict:
        try:
            group = gov.store.get_group(group_id)
        except ValueError:
            raise HTTPException(404, "分组不存在")
        require_group_scope(identity, group["domain_id"])
        return group

    @app.patch("/api/v1/groups/{group_id}")
    def update_group(group_id: str, body: GroupUpdateInput, payload: dict = Depends(permission("service.manage")),
                     who: str = Depends(actor), identity: Identity = Depends(get_identity)):
        scoped_group(group_id, identity)
        fields = {k: v for k, v in body.model_dump().items() if v is not None}
        return gov.update_group(group_id, actor=who, trace_id=payload.get("jti"), **fields)

    @app.delete("/api/v1/groups/{group_id}")
    def delete_group(group_id: str, request: Request, payload: dict = Depends(permission("service.manage")),
                     who: str = Depends(actor), identity: Identity = Depends(get_identity)):
        scoped_group(group_id, identity)
        result = gov.delete_group(group_id, actor=who, trace_id=payload.get("jti"))
        # Agent 成员引用在 runs.sqlite，分组删除时一并回收（回落未分组）。
        request.app.state.repositories.clear_group(group_id)
        return result

    @app.get("/api/v1/groups/{group_id}/members")
    def list_group_members(group_id: str, request: Request,
                           identity: Identity = Depends(get_identity)):
        try:
            group = gov.store.get_group(group_id)
        except ValueError:
            raise HTTPException(404, "分组不存在")
        access = ResourceAccess(gov.store, identity, kind=group["kind"])
        permission = "service.read" if group["kind"] == "service" else "agent.read"
        if not access.can_on_group(permission, group):
            raise IdentityError(403, "permission_denied", f"缺少权限：{permission}")
        if group["kind"] == "service":
            members = [{"id": s["id"], "name": s["name"], "domain_id": s["domain_id"],
                        "status": s["status"]} for s in gov.store.services_in_group(group_id)]
        else:
            members = [{"id": a["id"], "name": a["manifest"].get("package", {}).get("name", a["repo_id"]),
                        "domain_id": a.get("domain_id"), "status": a["status"]}
                       for a in request.app.state.repositories.list() if a.get("group_id") == group_id]
        return {"group": group, "members": members}

    @app.put("/api/v1/groups/{group_id}/members/{member_id}")
    def add_group_member(group_id: str, member_id: str, request: Request,
                         payload: dict = Depends(permission("service.manage")),
                         who: str = Depends(actor), identity: Identity = Depends(get_identity)):
        group = scoped_group(group_id, identity)
        if group["kind"] == "service":
            service = gov.store.get_service(member_id)
            require_group_scope(identity, service["domain_id"])
            return gov.add_service_group(member_id, group_id, actor=who, trace_id=payload.get("jti"))
        member = request.app.state.repositories.get(member_id)
        require_group_scope(identity, member.get("domain_id"))
        request.app.state.repositories.update(member_id, group_id=group_id)
        gov.store.audit(domain_id=member.get("domain_id"), user_id=who, trace_id=payload.get("jti"),
                        level="gateway", action="group.member_add",
                        detail={"group_id": group_id, "agent_id": member_id})
        return request.app.state.repositories.get(member_id)

    @app.delete("/api/v1/groups/{group_id}/members/{member_id}")
    def remove_group_member(group_id: str, member_id: str, request: Request,
                            payload: dict = Depends(permission("service.manage")),
                            who: str = Depends(actor), identity: Identity = Depends(get_identity)):
        group = scoped_group(group_id, identity)
        if group["kind"] == "service":
            service = gov.store.get_service(member_id)
            if group_id not in (service.get("group_ids") or []):
                raise HTTPException(404, "成员不在该分组")
            return gov.remove_service_group(member_id, group_id, actor=who, trace_id=payload.get("jti"))
        member = request.app.state.repositories.get(member_id)
        if member.get("group_id") != group_id:
            raise HTTPException(404, "成员不在该分组")
        request.app.state.repositories.update(member_id, group_id=None)
        gov.store.audit(domain_id=member.get("domain_id"), user_id=who, trace_id=payload.get("jti"),
                        level="gateway", action="group.member_remove",
                        detail={"group_id": group_id, "agent_id": member_id})
        return request.app.state.repositories.get(member_id)

    @app.put("/api/v1/deployments/{deployment_id}/groups")
    def set_deployment_groups(deployment_id: str, body: dict,
                              payload: dict = Depends(permission("service.manage")),
                              who: str = Depends(actor),
                              identity: Identity = Depends(get_identity)):
        from ..service_store import ServiceStore
        if ServiceStore(config.data).deployment(deployment_id) is None:
            raise HTTPException(404, "托管部署不存在")
        group_ids = body.get("group_ids")
        if not isinstance(group_ids, list) or not all(isinstance(item, str) for item in group_ids):
            raise HTTPException(400, "group_ids 必须是字符串数组")
        require_group_ids_scope(identity, group_ids)
        try:
            result = gov.store.set_deployment_groups(deployment_id, group_ids)
        except ValueError as error:
            raise HTTPException(400, str(error))
        gov.store.audit(domain_id=None, user_id=who, trace_id=payload.get("jti"), level="gateway",
                        action="deployment.groups_set",
                        detail={"deployment_id": deployment_id, "group_ids": result})
        return {"deployment_id": deployment_id, "group_ids": result}

    def public_agent(agent: dict) -> dict:
        """Expose the catalog fields the UI needs, not local roots/pids/manifests."""
        manifest = agent.get("manifest") or {}
        package = manifest.get("package") or {}
        task = manifest.get("task") or {}
        return {
            "id": agent["id"],
            "repo_id": agent.get("repo_id"),
            "name": package.get("name") or agent.get("repo_id") or agent["id"],
            "description": task.get("default", ""),
            "status": agent.get("status"),
            "enabled": bool(agent.get("enabled")),
            "service_alive": bool(agent.get("service_alive")),
            "commit_sha": agent.get("commit_sha"),
            "namespace": agent.get("namespace"),
            "group_id": agent.get("group_id"),
            "domain_id": agent.get("domain_id"),
            "manifest": {"package": {"name": package.get("name") or agent.get("repo_id") or agent["id"]}},
        }

    @app.get("/api/v1/agents")
    def list_agents(request: Request, identity: Identity = Depends(get_identity)):
        access = ResourceAccess(gov.store, identity, kind="agent")
        return [public_agent(agent) for agent in request.app.state.repositories.list()
                if access.can("agent.read", agent)]

    @app.post("/api/v1/memberships", status_code=201)
    def add_membership(body: MembershipInput, payload: dict = Depends(permission("user.manage")),
                       who: str = Depends(actor), identity: Identity = Depends(get_identity)):
        require_not_platform_admin(body.user_id)
        require_self_edit_forbidden(identity, body.user_id)
        require_user_scope(identity, body.user_id)
        require_domain_scope(identity, body.domain_id)
        return gov.add_membership(body.user_id, body.domain_id, actor=who, trace_id=payload.get("jti"))

    @app.delete("/api/v1/memberships")
    def remove_membership(body: MembershipInput, payload: dict = Depends(permission("user.manage")),
                          who: str = Depends(actor), identity: Identity = Depends(get_identity)):
        require_not_platform_admin(body.user_id)
        require_self_edit_forbidden(identity, body.user_id)
        require_user_scope(identity, body.user_id)
        require_domain_scope(identity, body.domain_id)
        gov.remove_membership(body.user_id, body.domain_id, actor=who, trace_id=payload.get("jti"))
        return {"ok": True}

    def require_not_platform_admin(user_id: str):
        """平台管理员（全局 platform_admin 角色）的权限不可被授予/撤销修改。"""
        if is_platform_admin(gov, user_id):
            raise HTTPException(403, "平台管理员的权限不可修改")

    ADMIN_PERMISSIONS = {"system.manage", "domain.manage", "user.manage",
                         "role.manage", "quota.manage"}

    def platform_like(identity: Identity) -> bool:
        return bool(identity.platform_admin or identity.is_bootstrap)

    def require_self_edit_forbidden(identity: Identity, user_id: str):
        if identity.user_id == user_id:
            raise IdentityError(403, "self_edit_forbidden", "不能修改自己的授权或域成员")

    def require_user_scope(identity: Identity, user_id: str):
        """域管理员只能读写与自己有交集的用户；平台管理员不受限。"""
        if platform_like(identity):
            return
        try:
            user = gov.store.get_user(user_id)
        except ValueError:
            raise HTTPException(404, "用户不存在")
        domains = {row["domain_id"] for row in gov.store.list_memberships(user_id)}
        if user.get("home_domain_id"):
            domains.add(user["home_domain_id"])
        if not domains or not (domains & set(identity.domains)):
            raise IdentityError(403, "domain_forbidden", "只能管理自己所在域的用户")

    def require_domain_input(identity: Identity, domain_id: str | None) -> str:
        """非平台管理员新建用户时的归属域：必须显式/可推导，且不能越域。"""
        if platform_like(identity):
            return domain_id
        if domain_id is not None:
            if domain_id not in identity.domains:
                raise IdentityError(403, "domain_forbidden", "只能把用户放进自己所在域")
            return domain_id
        if identity.current_domain:
            return identity.current_domain
        if len(identity.domains) == 1:
            return next(iter(identity.domains))
        raise IdentityError(400, "domain_required", "请选择用户归属域")

    def require_admin_permissions_authority(identity: Identity, permissions: list[str]):
        if set(permissions or []) & ADMIN_PERMISSIONS and not platform_like(identity):
            raise IdentityError(403, "admin_grant_forbidden",
                                "只有平台管理员可以授予管理员权限")

    def require_group_ids_scope(identity: Identity, group_ids: list[str]):
        for group_id in group_ids or []:
            scoped_group(group_id, identity)

    def require_role_group_scope(identity: Identity, role_id: str):
        """A domain admin may only hand out roles whose groups are in their domains."""
        try:
            role = gov.store.get_role(role_id)
        except ValueError:
            raise HTTPException(404, "角色不存在")
        require_group_ids_scope(identity, role.get("group_ids", []))

    def require_platform_admin(identity: Identity):
        if not (identity.platform_admin or identity.is_bootstrap):
            raise IdentityError(403, "admin_grant_forbidden", "只有平台管理员可以管理 SSO 映射")

    def require_admin_role_authority(identity: Identity, role_id: str):
        """管理员级角色（含任一 *.manage）只能由平台管理员授予/撤销/修改。

        普通域管理员可以分配业务角色，但不能把管理员能力转授给他人，否则任何一个
        ``role.manage`` 持有者都能把自己或他人提升为平台管理员。
        """
        if identity.platform_admin or identity.is_bootstrap:
            return
        try:
            role = gov.store.get_role(role_id)
        except ValueError:
            raise HTTPException(404, "角色不存在")
        if set(role["permissions"]) & ADMIN_PERMISSIONS:
            raise IdentityError(403, "admin_grant_forbidden",
                                "只有平台管理员可以授予或撤销管理员角色")

    def grant_by_id(table: str, grant_id: str) -> dict:
        try:
            return gov.store.get_role_grant(grant_id) if table == "user_roles" \
                else gov.store.get_permission_grant(grant_id)
        except ValueError:
            raise HTTPException(404, "授权不存在")

    @app.post("/api/v1/grants/roles", status_code=201)
    def grant_role(body: RoleGrantInput, payload: dict = Depends(permission("role.manage")),
                   who: str = Depends(actor), identity: Identity = Depends(get_identity)):
        require_not_platform_admin(body.user_id)
        require_self_edit_forbidden(identity, body.user_id)
        require_user_scope(identity, body.user_id)
        require_admin_role_authority(identity, body.role_id)
        require_role_group_scope(identity, body.role_id)
        if body.domain_id is not None:
            require_domain_scope(identity, body.domain_id)
        if body.group_id is not None:
            scoped_group(body.group_id, identity)
        return gov.grant_role(body.user_id, body.role_id, domain_id=body.domain_id, group_id=body.group_id,
                              actor=who, trace_id=payload.get("jti"))

    @app.delete("/api/v1/grants/roles/{grant_id}")
    def revoke_role(grant_id: str, payload: dict = Depends(permission("role.manage")),
                    who: str = Depends(actor), identity: Identity = Depends(get_identity)):
        grant = grant_by_id("user_roles", grant_id)
        require_not_platform_admin(grant["user_id"])
        require_self_edit_forbidden(identity, grant["user_id"])
        require_user_scope(identity, grant["user_id"])
        require_admin_role_authority(identity, grant["role_id"])
        gov.revoke_role(grant_id, actor=who, trace_id=payload.get("jti"))
        return {"ok": True}

    @app.post("/api/v1/grants/permissions", status_code=201)
    def grant_permission(body: PermissionGrantInput, payload: dict = Depends(permission("role.manage")),
                         who: str = Depends(actor), identity: Identity = Depends(get_identity)):
        require_not_platform_admin(body.user_id)
        require_self_edit_forbidden(identity, body.user_id)
        require_user_scope(identity, body.user_id)
        require_admin_permissions_authority(identity, [body.permission])
        if body.domain_id is not None:
            require_domain_scope(identity, body.domain_id)
        if body.group_id is not None:
            scoped_group(body.group_id, identity)
        return gov.grant_permission(body.user_id, body.permission, domain_id=body.domain_id, group_id=body.group_id,
                                    effect=body.effect, actor=who, trace_id=payload.get("jti"))

    @app.delete("/api/v1/grants/permissions/{grant_id}")
    def revoke_permission(grant_id: str, payload: dict = Depends(permission("role.manage")),
                          who: str = Depends(actor), identity: Identity = Depends(get_identity)):
        grant = grant_by_id("user_permissions", grant_id)
        require_not_platform_admin(grant["user_id"])
        require_self_edit_forbidden(identity, grant["user_id"])
        require_user_scope(identity, grant["user_id"])
        permission_name = next((item["name"] for item in gov.list_permissions()
                                if item["id"] == grant["permission_id"]), None)
        if permission_name in ADMIN_PERMISSIONS:
            require_platform_admin(identity)
        gov.revoke_permission(grant_id, actor=who, trace_id=payload.get("jti"))
        return {"ok": True}

    @app.get("/api/v1/users/{user_id}/grants")
    def list_user_grants(user_id: str, _: dict = Depends(permission("role.manage")),
                         identity: Identity = Depends(get_identity)):
        gov.store.get_user(user_id)
        require_user_scope(identity, user_id)
        return {"roles": gov.list_user_roles(user_id), "permissions": gov.list_user_permissions(user_id),
                "protected": is_platform_admin(gov, user_id)}

    @app.get("/api/v1/idp-mappings")
    def list_idp_mappings(identity: Identity = Depends(get_identity)):
        require_platform_admin(identity)
        mappings = gov.store.list_idp_group_mappings()
        mappable = [role for role in gov.store.list_roles()
                    if not (set(role["permissions"]) & ADMIN_PERMISSIONS)]
        return {"items": mappings, "unmatched_departments": gov.store.unmatched_departments(),
                "known_departments": gov.store.list_known_departments(),
                "mappable_roles": [{"id": role["id"], "name": role["name"],
                                    "is_builtin": role["is_builtin"]} for role in mappable]}

    @app.post("/api/v1/idp-mappings", status_code=201)
    def create_idp_mapping(body: IdpMappingInput, payload: dict = Depends(current_user),
                           who: str = Depends(actor), identity: Identity = Depends(get_identity)):
        require_platform_admin(identity)
        try:
            role = gov.store.get_role(body.role_id)
        except ValueError:
            raise HTTPException(404, "角色不存在")
        if set(role["permissions"]) & ADMIN_PERMISSIONS:
            raise IdentityError(403, "admin_grant_forbidden", "管理员级角色不能由 SSO 映射授予")
        try:
            mapping = gov.store.create_idp_group_mapping(body.claim, body.match, body.role_id)
        except ValueError as error:
            raise HTTPException(400, str(error))
        # 已有部门新增映射后，立即刷新该部门成员的映射权限。
        refreshed = gov.reapply_department_mapping(body.match, actor=who,
                                                   trace_id=payload.get("jti"))
        return {**mapping, "refreshed_users": refreshed}

    @app.delete("/api/v1/idp-mappings/{mapping_id}")
    def delete_idp_mapping(mapping_id: str, identity: Identity = Depends(get_identity)):
        require_platform_admin(identity)
        try:
            gov.store.delete_idp_group_mapping(mapping_id)
        except ValueError as error:
            raise HTTPException(404, str(error))
        return {"ok": True}

    @app.get("/api/v1/audit")
    def list_audit(domain_id: str | None = None, user_id: str | None = None, trace_id: str | None = None,
                   limit: int = 100, _: dict = Depends(permission("audit.read")),
                   identity: Identity = Depends(get_identity)):
        limit = max(1, min(limit, 500))
        domain_ids = None
        if not platform_like(identity):
            if domain_id is not None and domain_id not in identity.domains:
                raise IdentityError(403, "domain_forbidden", "只能读取自己所在域的审计")
            domain_ids = sorted(identity.domains)
        return gov.list_audit(domain_id=domain_id, user_id=user_id, trace_id=trace_id,
                              limit=limit, domain_ids=domain_ids)

    # ---- 服务注册中心 ----
    def redact_service(service: dict, identity: Identity) -> dict:
        """非服务管理员只看目录元数据，不返回 endpoint/凭据引用。"""
        if platform_like(identity) or identity.can("service.write") or identity.can("service.manage"):
            return service
        return {**service, "endpoint": "", "credential_ref": None}

    @app.get("/api/v1/registry/services")
    def registry_list(domain_id: str | None = None, request: Request = None,
                      identity: Identity = Depends(get_identity)):
        scope = domain_id or (request.headers.get("x-domain-id") if request else None)
        return [redact_service(service, identity) for service in registry.visible(identity, scope)]

    @app.post("/api/v1/registry/services", status_code=201)
    def registry_register(body: ServiceInput, payload: dict = Depends(permission("service.write")),
                          who: str = Depends(actor), identity: Identity = Depends(get_identity)):
        if identity.user_type == "service":
            raise IdentityError(403, "service_account_forbidden",
                                "服务账号不能注册服务")
        if body.transport == "embedded" and not platform_like(identity):
            raise IdentityError(403, "admin_grant_forbidden",
                                "只有平台管理员可以注册嵌入式（本机命令）服务")
        if body.credential_ref and not platform_like(identity):
            raise IdentityError(403, "admin_grant_forbidden",
                                "只有平台管理员可以为服务绑定凭据")
        if body.credential_ref and body.credential_ref not in getattr(config, "service_credentials", frozenset()):
            raise HTTPException(400, "凭据引用不在 services.credential_env 白名单")
        require_domain_scope(identity, body.domain_id)
        for group_id in body.group_ids:
            require_group_scope(identity, scoped_group(group_id, identity)["domain_id"])
        return registry.register(body.domain_id, body.name, body.transport, body.endpoint or "",
                                 group_id=body.group_id, group_ids=body.group_ids,
                                 credential_ref=body.credential_ref,
                                 description=body.description, actor=who, trace_id=payload.get("jti"))

    @app.get("/api/v1/registry/services/{service_id}")
    def registry_get(service_id: str, identity: Identity = Depends(get_identity)):
        scoped_service(service_id, identity)
        return redact_service(registry.get(service_id), identity)

    @app.patch("/api/v1/registry/services/{service_id}")
    def registry_update(service_id: str, body: dict, payload: dict = Depends(current_user),
                        who: str = Depends(actor), identity: Identity = Depends(get_identity)):
        service = scoped_service(service_id, identity, permission="service.write", write=True)
        if service["transport"] == "embedded" and not platform_like(identity):
            raise IdentityError(403, "admin_grant_forbidden",
                                "只有平台管理员可以修改嵌入式（本机命令）服务")
        allowed = {"name", "transport", "endpoint", "credential_ref", "group_id", "group_ids",
                   "status", "description"}
        fields = {k: body[k] for k in allowed if k in body}
        sensitive = {"endpoint", "credential_ref", "transport"} & set(fields)
        if sensitive and not platform_like(identity):
            raise IdentityError(403, "admin_grant_forbidden",
                                "只有平台管理员可以修改服务 endpoint/凭据/传输方式")
        if fields.get("transport") == "embedded" and not platform_like(identity):
            raise IdentityError(403, "admin_grant_forbidden",
                                "只有平台管理员可以注册嵌入式（本机命令）服务")
        if "credential_ref" in fields and fields["credential_ref"] \
                and fields["credential_ref"] not in getattr(config, "service_credentials", frozenset()):
            raise HTTPException(400, "凭据引用不在 services.credential_env 白名单")
        group_ids = fields.get("group_ids")
        if group_ids is None and "group_id" in fields:
            group_ids = [fields["group_id"]] if fields["group_id"] else []
        for group_id in group_ids or []:
            try:
                group = gov.store.get_group(group_id)
            except ValueError:
                raise HTTPException(404, "分组不存在")
            require_group_scope(identity, group["domain_id"])
            # 域内分组只能挂本域服务；跨域分组（domain_id IS NULL）可共享。
            if group["domain_id"] is not None and group["domain_id"] != service["domain_id"]:
                raise HTTPException(400, "分组不属于该服务的域")
        return registry.update(service_id, actor=who, trace_id=payload.get("jti"), **fields)

    @app.delete("/api/v1/registry/services/{service_id}")
    def registry_remove(service_id: str, payload: dict = Depends(current_user),
                        who: str = Depends(actor), identity: Identity = Depends(get_identity)):
        scoped_service(service_id, identity, permission="service.manage", write=True)
        registry.remove(service_id, actor=who, trace_id=payload.get("jti"))
        return {"ok": True}

    @app.put("/api/v1/registry/services/{service_id}/tools")
    def registry_tools(service_id: str, body: ServiceToolsInput,
                       payload: dict = Depends(current_user), who: str = Depends(actor),
                       identity: Identity = Depends(get_identity)):
        scoped_service(service_id, identity, permission="service.write", write=True)
        return registry.set_tools(service_id, body.tools, actor=who, trace_id=payload.get("jti"))

    @app.post("/api/v1/registry/services/{service_id}/check")
    def registry_check(service_id: str, payload: dict = Depends(current_user),
                       who: str = Depends(actor), identity: Identity = Depends(get_identity)):
        service = scoped_service(service_id, identity)
        if service["transport"] == "embedded" and not platform_like(identity):
            raise IdentityError(403, "admin_grant_forbidden",
                                "只有平台管理员可以触发嵌入式服务")
        return registry.check(service_id, actor=who, trace_id=payload.get("jti"))

    @app.get("/api/v1/registry/services/{service_id}/server-json")
    def registry_server_json(service_id: str, identity: Identity = Depends(get_identity)):
        scoped_service(service_id, identity, permission="service.write", write=True)
        return registry.server_json(service_id)

    # ---- 网关 ----
    @app.post("/api/v1/gateway/call")
    def gateway_call(body: GatewayCallInput, payload: dict = Depends(current_user), request: Request = None,
                     identity: Identity = Depends(get_identity)):
        try:
            return gateway.call(service_id=body.service_id, tool=body.tool, arguments=body.arguments,
                                user_id=payload["sub"],
                                domain_id=request.headers.get("x-domain-id") if request else None,
                                trace_id=payload.get("jti"), identity=identity)
        except PermissionError as error:
            raise HTTPException(403, str(error))
        except ValueError as error:
            raise HTTPException(404, str(error))

    @app.api_route("/api/v1/gateway/services/{service_id}/mcp", methods=["GET", "POST", "DELETE"])
    async def gateway_relay(service_id: str, request: Request, payload: dict = Depends(current_user),
                            identity: Identity = Depends(get_identity)):
        try:
            return await gateway.relay(service_id=service_id, user_id=payload["sub"], request=request,
                                       trace_id=payload.get("jti"), identity=identity)
        except PermissionError as error:
            raise HTTPException(403, str(error))
        except ValueError as error:
            raise HTTPException(404, str(error))
