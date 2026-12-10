"""治理层业务门面：身份、授权、分权分域与审计的受信任实现。

web/cli 层在调用前先做权限判定（身份在网关/中间件校验），本层不持有「当前用户」，
只暴露可复用的受信任操作；所有写操作可携带 ``actor``/``trace_id`` 写审计。
"""
from __future__ import annotations

import logging
import os
import secrets
import time
import uuid
from pathlib import Path

from . import auth
from .rbac import check, effective_permissions
from .store import ControlStore, SERVICE_GROUP_PERMISSIONS


ADMIN_PERMISSIONS = {"system.manage", "domain.manage", "user.manage",
                     "role.manage", "quota.manage"}
DEFAULT_IDP_ROLE = "viewer"


class InheritedGrantError(ValueError):
    """直授命中角色已覆盖的服务；调用方应返回 409。"""


def _load_secret(root: Path) -> str:
    env = os.environ.get("AGENT_BASE_CONTROL_SECRET")
    if env:
        return env
    path = root / "control.secret"
    if path.is_file():
        return path.read_text(encoding="utf-8").strip()
    secret = secrets.token_hex(32)
    path.write_text(secret + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    return secret


def _public_user(user: dict) -> dict:
    return {k: v for k, v in user.items() if k not in {"password_hash", "api_key_hash"}}


class Governance:
    def __init__(self, config):
        self.config = config
        self.store = ControlStore(config.data)
        self._secret = _load_secret(config.data)
        legacy = self.store.legacy_permission_report()
        counts = {key: len(value) for key, value in legacy.items() if value}
        if counts:
            logging.getLogger(__name__).warning(
                "检测到旧权限模型残留 %s；请先运行 scripts/migrate_permission_legacy.py 做 dry-run/迁移",
                counts)

    # ---- 引导 ----
    def bootstrap(self, admin_password: str | None = None) -> dict:
        password = admin_password or os.environ.get("AGENT_BASE_ADMIN_PASSWORD")
        if not password or self.store.get_user_by_username("admin") is not None:
            return {"admin_created": False}
        user = self.store.create_user("admin", password=auth.hash_password(password),
                                      display_name="平台管理员", user_type="person")
        role = self.store.get_role_by_name("platform_admin")
        self.store.grant_role(user["id"], role["id"], granted_by="system")
        self.store.audit(domain_id=None, user_id=user["id"], trace_id=None, level="gateway",
                         action="auth.bootstrap", detail={"username": "admin"})
        return {"admin_created": True}

    # ---- 认证 ----
    def login(self, username: str, password: str) -> dict:
        user = self.store.get_user_by_username(username)
        if user is None or not user["password_hash"]:
            raise ValueError("用户名或密码错误")
        if user["status"] == "disabled":
            raise ValueError("账号已停用")
        if user["status"] == "locked" and user["locked_until"] > time.time():
            raise ValueError("账号已锁定，请稍后再试")
        if not auth.verify_password(password, user["password_hash"]):
            failed = user["failed_count"] + 1
            fields = {"failed_count": failed}
            if failed >= 5:
                fields.update(status="locked", locked_until=time.time() + 300)
            self.store.update_user(user["id"], **fields)
            raise ValueError("用户名或密码错误")
        self.store.update_user(user["id"], failed_count=0, locked_until=0, status="active")
        return self._issue_session(user)

    def login_with_api_key(self, key: str) -> dict:
        user = self.store.get_user_by_api_key_hash(auth.hash_api_key(key))
        if user is None:
            raise ValueError("无效的 API key")
        if user["status"] != "active":
            raise ValueError("账号不可用")
        return self._issue_session(user)

    def login_with_identity(self, identity: dict, *, enricher=None) -> dict:
        """企业内网账号（OSS 代理）身份登录：身份 → 映射/建号 → 签发 JWT。

        身份已由 OSS 代理登录客户端（``OssProxyLoginManager``）用 client_code 轮询
        getToken + getUserDetail 校验，这里只做「工号 → 平台账号」映射与审计。

        目录查询只在**首次建号**时按需发生（``enricher`` 补部门/姓名）；后续登录
        复用已落库的部门、不重复查询、不重算映射——部门刷新由管理员在成员授权页
        点「刷新部门」手动触发。
        """
        w3account = identity["w3account"]
        user = self.store.get_user_by_w3account(w3account)
        first_login = False
        if user is None:
            # 首次登录才查目录补部门/姓名（避免每次登录都查 LDAP/ADO）。
            if enricher is not None and (not identity.get("department") or not identity.get("name")):
                identity = {**identity, **enricher.enrich(identity)}
            user = self._auto_provision(w3account, identity)
            first_login = True
        if user["status"] == "disabled":
            raise ValueError("账号已停用")
        if user["status"] == "locked" and user["locked_until"] > time.time():
            raise ValueError("账号已锁定，请稍后再试")
        # 显示名用姓名；只在占位值（空 / 工号 / 旧部门名）时同步，避免覆盖管理员手工改过的名字。
        name = (identity.get("name") or "").strip()
        placeholder = {None, "", user.get("username"), w3account,
                       user.get("huawei_w3account"), identity.get("department", "")}
        if user.get("display_name") in placeholder:
            target = name or w3account          # 没有姓名时回落工号，不再用部门当显示名
            if user.get("display_name") != target:
                user = self.store.update_user(user["id"], display_name=target)
        self.store.audit(domain_id=user["home_domain_id"], user_id=user["id"], trace_id=None,
                         level="gateway", action="auth.oss_login",
                         detail={"w3account": w3account, "first_login": first_login,
                                 "department": identity.get("department", ""),
                                 "name": identity.get("name", ""),
                                 "region": identity.get("region", "")})
        return self._issue_session(user)

    @staticmethod
    def _match_department(department: str, pattern: str) -> bool:
        if not department:
            return False
        pattern = pattern.strip()
        if pattern.endswith("/*"):
            return department.startswith(pattern[:-1])
        return department == pattern

    @staticmethod
    def _mappable_role(role: dict) -> bool:
        """管理员级角色不允许由 IdP 映射，必须由平台管理员手工授予。"""
        return not (set(role["permissions"]) & ADMIN_PERMISSIONS)

    def _resolve_idp_roles(self, department: str) -> list[dict]:
        if not department:
            return []
        matched: list[dict] = []
        for mapping in self.store.list_idp_group_mappings():
            if not mapping.get("enabled") or mapping["claim"] != "department":
                continue
            if not self._match_department(department, mapping["match"]):
                continue
            try:
                role = self.store.get_role(mapping["role_id"])
            except ValueError:
                continue
            if self._mappable_role(role) and role["id"] not in {item["id"] for item in matched}:
                matched.append(role)
        return matched

    def _auto_provision(self, w3account: str, identity: dict | None = None) -> dict:
        """首次工号自动建号：按部门映射授予业务角色；未命中回落默认低权角色。"""
        profile = identity or {}
        domains = self.store.list_domains()
        if not domains:
            raise ValueError("未初始化默认域")
        domain_id = domains[0]["id"]
        department = (profile.get("department") or "").strip()
        available = profile.get("attributes_available", True)
        name = (profile.get("name") or "").strip()
        username = w3account
        if self.store.get_user_by_username(username) is not None:
            username = f"{w3account}@oss"
        user = self.store.create_user(username, user_type="person", huawei_w3account=w3account,
                                      display_name=name or w3account,
                                      home_domain_id=domain_id, department=department)
        mapped_roles = self._resolve_idp_roles(department) if available else []
        mapped = bool(mapped_roles)
        # 基线 viewer 始终授予（兜底），映射角色叠加授予（source='idp'）；两者职责分开、互不撤销。
        viewer = self.store.get_role_by_name(DEFAULT_IDP_ROLE)
        self.store.grant_role(user["id"], viewer["id"], granted_by="system", source="system")
        for role in mapped_roles:
            self.store.grant_role(user["id"], role["id"], granted_by="system",
                                  source="idp", source_ref=department)
        roles = [viewer] + mapped_roles
        self.store.add_membership(user["id"], domain_id)
        # 角色覆盖到的域自动补成员关系，否则授了也进不去。
        for role in roles:
            for group_id in role.get("group_ids", []):
                try:
                    group = self.store.get_group(group_id)
                except ValueError:
                    continue
                if group.get("domain_id"):
                    self.store.add_membership(user["id"], group["domain_id"])
        self.store.audit(domain_id=domain_id, user_id=user["id"], trace_id=None,
                         level="gateway", action="auth.oidc_provision",
                         detail={"w3account": w3account, "department": department,
                                 "attributes_available": available,
                                 "roles": [role["name"] for role in roles],
                                 "source": "idp" if mapped else "default",
                                 "unmatched_department": department if department and not mapped else None})
        return user

    def reapply_idp_roles(self, user_id: str, department: str) -> list[str]:
        """按部门重算 IdP 映射角色：撤销不再命中的、授予新命中的，返回命中角色 id。

        只管理 ``source='idp'`` 的映射角色；基线 ``viewer``（``source='system'``）
        始终保留不撤销，手工角色（``source='manual'``）也不动——三者职责分开、叠加授权。
        """
        desired = [role["id"] for role in self._resolve_idp_roles(department)]
        desired_set = set(desired)
        current_idp = {grant["role_id"] for grant in self.store.list_user_roles(user_id)
                       if grant.get("source") == "idp"}
        for grant in self.store.list_user_roles(user_id):
            if grant.get("source") == "idp" and grant["role_id"] not in desired_set:
                self.store.revoke_role(grant["id"])
        for role_id in desired:
            if role_id not in current_idp:
                self.store.grant_role(user_id, role_id, granted_by="system",
                                      source="idp", source_ref=department)
        # 角色覆盖到的域自动补成员关系，否则授了也进不去。
        for role_id in desired:
            try:
                role = self.store.get_role(role_id)
            except ValueError:
                continue
            for group_id in role.get("group_ids", []):
                try:
                    group = self.store.get_group(group_id)
                except ValueError:
                    continue
                if group.get("domain_id"):
                    self.store.add_membership(user_id, group["domain_id"])
        return desired

    def refresh_user_department(self, user_id: str, directory, *,
                                actor: str | None = None, trace_id: str | None = None) -> dict:
        """重新查询某成员的部门并刷新其部门映射权限。

        ``directory`` 是 ``sso.directory`` 里按环境选出的目录后端（ADO/LDAP/Mock）。
        按 ``w3account`` 查回最新部门；**查不到（空结果/异常）时保留原部门，不清空**，
        再 ``reapply_idp_roles`` 同步映射角色。
        """
        user = self.store.get_user(user_id)
        w3account = (user.get("huawei_w3account") or "").strip()
        department = (user.get("department") or "")
        if w3account:
            try:
                from ..sso.directory import IdentityEnricher
                enriched = IdentityEnricher(directory).enrich({"w3account": w3account})
                if enriched.get("department"):
                    department = enriched["department"].strip()
            except Exception:  # noqa: BLE001 - 目录不可达只保留原值，不阻断
                pass
        self.store.update_user(user_id, department=department)
        roles = self.reapply_idp_roles(user_id, department)
        self.store.audit(domain_id=user.get("home_domain_id"), user_id=actor, trace_id=trace_id,
                         level="gateway", action="user.department_refresh",
                         detail={"target": user_id, "w3account": w3account,
                                 "department": department, "roles": roles})
        return {"department": department, "mapped_roles": roles,
                "user": _public_user(self.store.get_user(user_id))}

    def refresh_all_departments(self, directory, *,
                                actor: str | None = None, trace_id: str | None = None) -> dict:
        """重新查询所有 OSS 用户的部门并刷新其部门映射权限（批量）。

        逐个按 ``w3account`` 查目录；**查不到（空结果/异常）保留原部门，不清空**，
        再 ``reapply_idp_roles`` 重算映射。返回处理汇总。
        """
        from ..sso.directory import IdentityEnricher

        enricher = IdentityEnricher(directory)
        updated = 0
        for user in self.store.list_users_with_w3account():
            w3account = (user.get("huawei_w3account") or "").strip()
            if not w3account:
                continue
            department = (user.get("department") or "")
            try:
                enriched = enricher.enrich({"w3account": w3account})
                if enriched.get("department"):
                    department = enriched["department"].strip()
            except Exception:  # noqa: BLE001 - 单个目录查询失败只保留原值，不阻断批量
                pass
            self.store.update_user(user["id"], department=department)
            self.reapply_idp_roles(user["id"], department)
            updated += 1
        self.store.audit(domain_id=None, user_id=actor, trace_id=trace_id, level="gateway",
                         action="user.departments_refresh_all", detail={"updated": updated})
        return {"updated": updated}

    def reapply_department_mapping(self, department: str, *,
                                   actor: str | None = None, trace_id: str | None = None) -> int:
        """对某部门（支持 ``前缀/*`` 模式）下的所有成员重算 IdP 映射角色。

        用于「已有部门新增/修改映射后刷新权限」。返回处理的用户数。
        """
        count = 0
        for user in self.store.list_users_with_department():
            if not self._match_department(user.get("department") or "", department):
                continue
            self.reapply_idp_roles(user["id"], user["department"])
            count += 1
        if count:
            self.store.audit(domain_id=None, user_id=actor, trace_id=trace_id, level="gateway",
                             action="idp.mapping_reapply",
                             detail={"department": department, "users": count})
        return count

    def _issue_session(self, user: dict, *, ttl: int | None = None) -> dict:
        payload = {
            "sub": user["id"], "username": user["username"], "user_type": user["user_type"],
            "home_domain_id": user["home_domain_id"], "jti": uuid.uuid4().hex,
        }
        if ttl is None:
            ttl = 1200 if user["user_type"] == "person" else 86400 * 30
        token = auth.issue_token(payload, self._secret, ttl=ttl)
        return {"token": token, "expires_in": ttl, "user": _public_user(user)}

    def decode(self, token: str) -> dict:
        return auth.decode_token(token, self._secret)

    def principal(self, user_id: str) -> dict:
        user = _public_user(self.store.get_user(user_id))
        user["roles"] = self.store.list_user_roles(user_id)
        user["domains"] = self.store.list_memberships(user_id)
        return user

    # ---- 域 ----
    def create_domain(self, code: str, name: str, description: str = "", *,
                      actor: str | None = None, trace_id: str | None = None, **extra) -> dict:
        domain = self.store.create_domain(code, name, description, **extra)
        self.store.audit(domain_id=domain["id"], user_id=actor, trace_id=trace_id, level="gateway",
                         action="domain.create", detail={"code": code})
        self._notify_namespaces()
        return domain

    def list_domains(self) -> list[dict]:
        return self.store.list_domains()

    def get_domain(self, domain_id: str) -> dict:
        return self.store.get_domain(domain_id)

    def update_domain(self, domain_id: str, *, actor: str | None = None, trace_id: str | None = None, **fields) -> dict:
        domain = self.store.update_domain(domain_id, **fields)
        self.store.audit(domain_id=domain_id, user_id=actor, trace_id=trace_id, level="gateway",
                         action="domain.update", detail=fields)
        self._notify_namespaces()
        return domain

    def _notify_namespaces(self) -> None:
        """Push the changed namespace set to running per-domain MCP packages.

        Best effort and off the request path: packages also pull the registry
        on start, and a failed push is recorded for the next change.
        """
        import threading

        from ..namespaces import push_all
        threading.Thread(target=push_all, args=(self.config,), daemon=True,
                         name="namespace-sync").start()

    # ---- 用户 ----
    def create_user(self, username: str, *, password: str | None = None, actor: str | None = None,
                    trace_id: str | None = None, **fields) -> dict:
        user_type = fields.get("user_type", "person")
        if user_type == "service":
            api_key = secrets.token_urlsafe(32)
            user = self.store.create_user(username, api_key=auth.hash_api_key(api_key), user_type="service", **{
                k: v for k, v in fields.items() if k != "user_type"})
            user = self._bind_default_domain(user, fields.get("home_domain_id"))
            self.store.audit(domain_id=user.get("home_domain_id"), user_id=actor, trace_id=trace_id,
                             level="gateway", action="user.create", detail={"username": username, "user_type": "service"})
            return {**_public_user(user), "api_key": api_key}
        if not password:
            raise ValueError("person 账号必须提供初始密码")
        user = self.store.create_user(username, password=auth.hash_password(password), **{
            k: v for k, v in fields.items() if k != "user_type"})
        user = self._bind_default_domain(user, fields.get("home_domain_id"))
        self.store.audit(domain_id=user.get("home_domain_id"), user_id=actor, trace_id=trace_id,
                         level="gateway", action="user.create", detail={"username": username, "user_type": "person"})
        return _public_user(user)

    def _bind_default_domain(self, user: dict, home_domain_id: str | None) -> dict:
        """单域部署下不暴露域管理：新建账号自动归属并加入默认域。

        存在多个域时恢复显式成员管理，避免静默把人加进默认域。
        """
        domains = self.store.list_domains()
        if not domains:
            return user
        if home_domain_id is None and user.get("home_domain_id") is None and len(domains) > 1:
            return user
        target = home_domain_id or user.get("home_domain_id") or domains[0]["id"]
        if user.get("home_domain_id") != target:
            user = self.store.update_user(user["id"], home_domain_id=target)
        self.store.add_membership(user["id"], target)
        return user

    def list_users(self) -> list[dict]:
        return [_public_user(u) for u in self.store.list_users()]

    def list_users_page(self, **filters) -> dict:
        from ..identity import is_platform_admin
        users, total = self.store.list_users_page(**filters)
        items = []
        for user in users:
            item = _public_user(user)
            item["protected"] = is_platform_admin(self, user["id"])
            items.append(item)
        return {"items": items, "total": total,
                "limit": filters.get("limit", 50), "offset": filters.get("offset", 0)}

    def set_user_roles(self, user_id: str, role_ids: list[str], *,
                       actor: str | None = None, trace_id: str | None = None) -> dict:
        before = sorted({grant["role_id"] for grant in self.store.list_user_roles(user_id)})
        after = self.store.set_user_roles(user_id, role_ids, granted_by=actor)
        if before != after:
            self.store.audit(domain_id=None, user_id=actor, trace_id=trace_id, level="gateway",
                             action="user.roles_set",
                             detail={"target": user_id, "before": before, "after": after})
        return {"role_ids": after}

    def service_access_states(self, user_id: str) -> list[dict]:
        """每个服务的直授状态：``locked`` = 权限来自角色/全局，不能再单独授予。

        权限可能按域授予（域管理员只在本域持有 ``service.read``）。直授页没有域
        上下文，因此按服务归属域判断该用户在该域是否已由角色覆盖，避免把已覆盖
        的格子显示成可直授，也不会把其他域的服务误标成锁定。
        """
        domain_ids = {row["domain_id"] for row in self.store.list_memberships(user_id)}
        domain_permissions = {
            domain_id: set(effective_permissions(self.store, user_id, domain_id))
            for domain_id in (domain_ids or {None})
        }
        group_permissions = self.store.role_group_permission_names(user_id)
        direct = self.store.service_permission_names(user_id)
        states = []
        for service in self.store.list_services():
            inherited = set(group_permissions.get(service.get("group_id"), set()))
            for group_id in service.get("group_ids") or []:
                inherited |= group_permissions.get(group_id, set())
            scopes = [service["domain_id"]] if service["domain_id"] in domain_permissions else [None]
            locked = "service.read" in inherited or any(
                "service.read" in domain_permissions.get(scope, set()) for scope in scopes)
            direct_permissions = direct.get(service["id"], set())
            states.append({
                "service_id": service["id"], "name": service["name"],
                "group_id": service.get("group_id"), "domain_id": service["domain_id"],
                "direct": sorted(direct_permissions),
                "locked": locked,
                "allowed": locked or "service.read" in direct_permissions,
            })
        return states

    def set_user_service_access(self, user_id: str, service_ids: list[str], *,
                                actor: str | None = None, trace_id: str | None = None) -> dict:
        """整集合写入个人直授：只保存 v1 的使用权限（service.read + tool.execute）。"""
        self.store.get_user(user_id)
        states = self.service_access_states(user_id)
        locked = {state["service_id"]: state["name"] for state in states if state["locked"]}
        conflicts = sorted(locked[service_id] for service_id in set(service_ids) if service_id in locked)
        if conflicts:
            raise InheritedGrantError("以下服务的权限来自角色，不能再单独授予：" + "、".join(conflicts))
        before = sorted(state["service_id"] for state in states if state["direct"])
        entries = {service_id: sorted(SERVICE_GROUP_PERMISSIONS) for service_id in service_ids}
        self.store.set_user_service_permissions(user_id, entries, granted_by=actor)
        after = sorted(set(service_ids))
        if before != after:
            self.store.audit(domain_id=None, user_id=actor, trace_id=trace_id, level="gateway",
                             action="user.service_permissions_set",
                             detail={"target": user_id, "before": before, "after": after})
        return {"service_ids": after}

    def set_user_domains(self, user_id: str, domain_ids: list[str], *,
                         actor: str | None = None, trace_id: str | None = None) -> dict:
        before = sorted({row["domain_id"] for row in self.store.list_memberships(user_id)})
        after = self.store.set_user_domains(user_id, domain_ids)
        if before != after:
            self.store.audit(domain_id=None, user_id=actor, trace_id=trace_id, level="gateway",
                             action="user.domains_set",
                             detail={"target": user_id, "before": before, "after": after})
        return {"domain_ids": after}

    def get_user(self, user_id: str) -> dict:
        return _public_user(self.store.get_user(user_id))

    def update_user(self, user_id: str, *, actor: str | None = None, trace_id: str | None = None, **fields) -> dict:
        user = self.store.update_user(user_id, **fields)
        self.store.audit(domain_id=user["home_domain_id"], user_id=actor, trace_id=trace_id,
                         level="gateway", action="user.update", detail={"user_id": user_id, **fields})
        return _public_user(user)

    # ---- 角色 / 权限 ----
    def create_role(self, name: str, *, actor: str | None = None, trace_id: str | None = None, **fields) -> dict:
        role = self.store.create_role(name, **fields)
        self.store.audit(domain_id=None, user_id=actor, trace_id=trace_id, level="gateway",
                         action="role.create", detail={"name": name})
        return role

    def list_roles(self) -> list[dict]:
        roles = self.store.list_roles()
        groups = {group["id"]: group for group in self.store.list_groups()}
        for role in roles:
            grouped: dict[str, list[str]] = {}
            for row in self.store.list_role_group_permissions(role["id"]):
                grouped.setdefault(row["group_id"], []).append(row["permission"])
            role["group_permissions"] = [
                {"group_id": group_id, "kind": groups.get(group_id, {}).get("kind", ""),
                 "permissions": sorted(names)}
                for group_id, names in sorted(grouped.items())]
            role["covered_domain_ids"] = sorted({
                groups[group_id]["domain_id"] for group_id in grouped
                if group_id in groups and groups[group_id].get("domain_id")})
        return roles

    def update_role(self, role_id: str, *, actor: str | None = None, trace_id: str | None = None, **fields) -> dict:
        before = self.store.get_role(role_id)
        role = self.store.update_role(role_id, **fields)
        before_state = {"permissions": sorted(before["permissions"]), "group_ids": sorted(before["group_ids"])}
        after_state = {"permissions": sorted(role["permissions"]), "group_ids": sorted(role["group_ids"])}
        if before_state != after_state:
            self.store.audit(domain_id=None, user_id=actor, trace_id=trace_id, level="gateway",
                             action="role.update",
                             detail={"role_id": role_id, "before": before_state, "after": after_state})
        return role

    def delete_role(self, role_id: str, *, actor: str | None = None, trace_id: str | None = None) -> dict:
        role = self.store.get_role(role_id)
        self.store.delete_role(role_id)
        self.store.audit(domain_id=None, user_id=actor, trace_id=trace_id, level="gateway",
                         action="role.delete",
                         detail={"role_id": role_id, "name": role["name"],
                                 "permissions": sorted(role["permissions"]),
                                 "group_ids": sorted(role["group_ids"])})
        return {"ok": True}

    def list_permissions(self) -> list[dict]:
        return self.store.list_permissions()

    # ---- 分组 ----
    def create_group(self, domain_id: str | None, kind: str, name: str, description: str = "",
                     *, actor: str | None = None, trace_id: str | None = None) -> dict:
        group = self.store.create_group(domain_id, kind, name, description)
        self.store.audit(domain_id=domain_id, user_id=actor, trace_id=trace_id, level="gateway",
                         action="group.create", detail={"name": name, "kind": kind,
                                                        "cross_domain": domain_id is None})
        return group

    def list_groups(self, domain_id: str | None = None) -> list[dict]:
        return self.store.list_groups(domain_id)

    def list_user_groups(self, user_id: str, kind: str | None = None) -> list[dict]:
        return self.store.user_granted_groups(user_id, kind)

    def update_group(self, group_id: str, *, actor: str | None = None, trace_id: str | None = None, **fields) -> dict:
        group = self.store.update_group(group_id, **fields)
        self.store.audit(domain_id=group["domain_id"], user_id=actor, trace_id=trace_id, level="gateway",
                         action="group.update", detail={"group_id": group_id, **fields})
        return group

    def delete_group(self, group_id: str, *, actor: str | None = None, trace_id: str | None = None) -> dict:
        group = self.store.get_group(group_id)
        self.store.delete_group(group_id)
        self.store.audit(domain_id=group["domain_id"], user_id=actor, trace_id=trace_id, level="gateway",
                         action="group.delete", detail={"group_id": group_id, "name": group["name"],
                                                        "kind": group["kind"]})
        return {"ok": True}

    def add_service_group(self, service_id: str, group_id: str, *, actor: str | None = None,
                          trace_id: str | None = None) -> dict:
        service = self.store.add_service_group(service_id, group_id)
        self.store.audit(domain_id=service["domain_id"], user_id=actor, trace_id=trace_id, level="gateway",
                         action="group.member_add", detail={"group_id": group_id, "service_id": service_id})
        return service

    def remove_service_group(self, service_id: str, group_id: str, *, actor: str | None = None,
                             trace_id: str | None = None) -> dict:
        service = self.store.remove_service_group(service_id, group_id)
        self.store.audit(domain_id=service["domain_id"], user_id=actor, trace_id=trace_id, level="gateway",
                         action="group.member_remove", detail={"group_id": group_id, "service_id": service_id})
        return service

    # ---- 成员 / 授权 ----
    def add_membership(self, user_id: str, domain_id: str, *, actor: str | None = None,
                       trace_id: str | None = None) -> dict:
        result = self.store.add_membership(user_id, domain_id)
        self.store.audit(domain_id=domain_id, user_id=actor, trace_id=trace_id, level="gateway",
                         action="membership.add", detail={"user_id": user_id, "domain_id": domain_id})
        return result

    def remove_membership(self, user_id: str, domain_id: str, *, actor: str | None = None,
                          trace_id: str | None = None):
        self.store.remove_membership(user_id, domain_id)
        self.store.audit(domain_id=domain_id, user_id=actor, trace_id=trace_id, level="gateway",
                         action="membership.remove", detail={"user_id": user_id, "domain_id": domain_id})

    def grant_role(self, user_id: str, role_id: str, *, domain_id: str | None = None, group_id: str | None = None,
                   actor: str | None = None, trace_id: str | None = None) -> dict:
        grant = self.store.grant_role(user_id, role_id, domain_id=domain_id, group_id=group_id, granted_by=actor)
        self.store.audit(domain_id=domain_id, user_id=actor, trace_id=trace_id, level="gateway",
                         action="role.grant", detail={"user_id": user_id, "role_id": role_id, "domain_id": domain_id})
        return grant

    def revoke_role(self, grant_id: str, *, actor: str | None = None, trace_id: str | None = None):
        self.store.revoke_role(grant_id)
        self.store.audit(domain_id=None, user_id=actor, trace_id=trace_id, level="gateway",
                         action="role.revoke", detail={"grant_id": grant_id})

    def grant_permission(self, user_id: str, permission: str, *, domain_id: str | None = None,
                         group_id: str | None = None, effect: str = "allow", actor: str | None = None,
                         trace_id: str | None = None) -> dict:
        grant = self.store.grant_permission(user_id, permission, domain_id=domain_id, group_id=group_id,
                                            effect=effect, granted_by=actor)
        self.store.audit(domain_id=domain_id, user_id=actor, trace_id=trace_id, level="gateway",
                         action="permission.grant",
                         detail={"user_id": user_id, "permission": permission, "effect": effect})
        return grant

    def revoke_permission(self, grant_id: str, *, actor: str | None = None, trace_id: str | None = None):
        self.store.revoke_permission(grant_id)
        self.store.audit(domain_id=None, user_id=actor, trace_id=trace_id, level="gateway",
                         action="permission.revoke", detail={"grant_id": grant_id})

    def list_user_roles(self, user_id: str) -> list[dict]:
        return self.store.list_user_roles(user_id)

    def list_user_permissions(self, user_id: str) -> list[dict]:
        return self.store.list_user_permissions(user_id)

    # ---- RBAC ----
    def effective_permissions(self, user_id: str, domain_id: str | None, group_id: str | None = None) -> list[str]:
        return sorted(effective_permissions(self.store, user_id, domain_id, group_id))

    def authorize(self, user_id: str, permission: str, domain_id: str | None, group_id: str | None = None) -> bool:
        return check(self.store, user_id, permission, domain_id, group_id)

    # ---- 审计 ----
    def list_audit(self, **filters) -> list[dict]:
        return self.store.list_audit(**filters)
