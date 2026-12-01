"""RBAC 求值：有效权限 = 角色权限并集 ∪ 直授 allow（v1 没有 deny，只有「有/没有权限」）。

域/组作用域收窄：只统计 ``domain_id ∈ {目标域, null}`` 且 ``group_id ∈ {目标组, null}``
的授权记录；``null`` 表示全局/全组。见 GOVERNANCE_DESIGN.md §4.1。

角色化改造（P0）在上面保留的旧语义之外，新增**按资源求值**：

- ``group_permissions``：角色 × 组 × 权限，来自 ``role_group_permissions``。
- ``service_permissions``：个人直授「用户 × 服务 × 权限」，只做加法。
- ``coverage``：用户被组覆盖的分组集合。它保留旧的「有组授权即按组收窄」规则，
  使得旧数据行为不变；没有组覆盖时回落到「成员域内全集」。
"""
from __future__ import annotations

from .store import ControlStore


def effective_permissions(store: ControlStore, user_id: str, domain_id: str | None,
                          group_id: str | None = None) -> set[str]:
    allowed = store.role_permission_names(user_id, domain_id, group_id)
    overrides = store.override_permission_names(user_id, domain_id, group_id)
    allowed |= overrides["allow"]
    # v1 明确不支持 deny：权限只做并集。存量 effect='deny' 行不再参与求值，
    # 上线前需人工确认（删除 deny 等于放弃一次「拒绝」，但拒绝本身已无语义）。
    return allowed


def check(store: ControlStore, user_id: str, permission: str, domain_id: str | None,
          group_id: str | None = None) -> bool:
    return permission in effective_permissions(store, user_id, domain_id, group_id)


def user_domains(store: ControlStore, user_id: str) -> list[str]:
    """用户可访问的域集合：成员域 + 全局授权覆盖的所有域。"""
    memberships = {m["domain_id"] for m in store.list_memberships(user_id)}
    # 全局角色（domain_id IS NULL）视为跨域生效，纳入所有已知域。
    return sorted(memberships)


class ResourceAccess:
    """按单个资源求值，集中「组内权限 ∪ 个人直授 ∪ 全局权限」的判定。

    构造时一次性取回用户在某个资源类型下的三份数据，因此可以在列表循环里复用，
    不会产生 N+1 查询。``kind`` 取 ``service`` / ``agent``，用于隔离两类分组的收窄。
    """

    def __init__(self, store: ControlStore, identity, *, kind: str = "service"):
        self.identity = identity
        self.kind = kind
        user_id = getattr(identity, "user_id", None)
        group_permissions = getattr(identity, "group_permissions", None)
        service_permissions = getattr(identity, "service_permissions", None)
        coverage = getattr(identity, "legacy_coverage", None)
        self.group_permissions = (
            group_permissions if group_permissions is not None
            else (store.role_group_permission_names(user_id) if user_id else {}))
        self.service_permissions = (
            service_permissions if service_permissions is not None
            else (store.service_permission_names(user_id) if user_id else {}))
        if coverage is None:
            self.coverage = frozenset(
                store.legacy_coverage_group_ids(user_id, kind) if user_id else ())
        else:
            self.coverage = frozenset(coverage.get(kind, frozenset()))

    def can(self, permission: str, resource: dict) -> bool:
        group_ids = resource.get("group_ids")
        if group_ids is None:
            single = resource.get("group_id")
            group_ids = [single] if single else []
        group_ids = [group_id for group_id in group_ids if group_id]
        if any(permission in self.group_permissions.get(group_id, frozenset())
               for group_id in group_ids):
            return True
        if permission in self.service_permissions.get(resource.get("id"), frozenset()):
            return True
        if not self.identity.can(permission):
            return False
        # 旧语义：有组覆盖时全局权限按组收窄，否则回落到成员域内全集。
        if self.coverage:
            return any(group_id in self.coverage for group_id in group_ids)
        return resource.get("domain_id") in self.identity.domains

    def can_on_group(self, permission: str, group: dict) -> bool:
        """分组本身的读取门：组内角色权限 ∪ 全局权限（按覆盖/域收窄）。

        与 ``can`` 不同，分组没有 ``domain_id`` 之外的资源归属；跨域组
        (``domain_id IS NULL``) 对持有全局权限的成员可见。
        """
        group_id = group.get("id")
        if group_id and permission in self.group_permissions.get(group_id, frozenset()):
            return True
        if not self.identity.can(permission):
            return False
        if self.coverage:
            return bool(group_id) and group_id in self.coverage
        domain_id = group.get("domain_id")
        return domain_id is None or domain_id in self.identity.domains
