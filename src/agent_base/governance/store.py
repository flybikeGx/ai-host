"""治理层数据模型：独立 ``control.sqlite``，保存域/用户/角色/权限/分组/审计。

与 ``store.py``（执行状态库）物理分离，二者只经 ``workspace_id/domain_id`` 契约关联，
不合并单库，符合「控制面与用户数据分离」的边界（见 GOVERNANCE_DESIGN.md §7.9）。
"""
from __future__ import annotations

import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path


BUILTIN_PERMISSIONS = [
    "system.manage", "domain.manage", "user.manage", "role.manage", "quota.manage",
    "service.read", "service.write", "service.manage",
    "tool.execute",
    "agent.run", "agent.read", "agent.cancel",
    "task.read", "task.write", "task.run",
    "resource.read", "resource.write", "resource.connect",
    "file.read", "file.write", "file.delete",
    "audit.read",
    # Knowledge base, checked in the domain that owns the project:
    # write = publish/edit documents, admin = review submissions, manage projects.
    "knowledge.write", "knowledge.admin",
]

# v1 只有「有/没有权限」二元语义：组只授予使用能力，管理（write/manage/cancel）留给管理员角色。
# 服务组承载 service.read + tool.execute，Agent 组承载 agent.read + agent.run。
SERVICE_GROUP_PERMISSIONS = {"service.read", "tool.execute"}
AGENT_GROUP_PERMISSIONS = {"agent.read", "agent.run"}

BUILTIN_ROLES = {
    "platform_admin": {
        "description": "平台管理员：系统配置 + 全部域/用户/角色管理",
        "permissions": set(BUILTIN_PERMISSIONS),
    },
    "auditor": {
        "description": "审计员：跨域只读（审计 + 资源）",
        "permissions": {"service.read", "agent.read", "task.read", "resource.read", "file.read", "audit.read"},
    },
    "domain_admin": {
        "description": "域管理员：本域用户/角色/服务/资源/配额管理",
        "permissions": {
            "user.manage", "role.manage", "service.manage", "quota.manage",
            "service.read", "service.write", "tool.execute",
            "agent.run", "agent.read", "agent.cancel",
            "task.read", "task.write", "task.run",
            "resource.read", "resource.write", "resource.connect",
            "file.read", "file.write", "file.delete", "audit.read",
            "knowledge.write", "knowledge.admin",
        },
    },
    "developer": {
        "description": "开发者/普通成员：用知识库、服务、Agent、资源",
        "permissions": {
            "service.read", "tool.execute", "agent.run", "agent.read", "agent.cancel",
            "task.read", "task.write", "task.run",
            "resource.read", "resource.connect",
            "file.read", "file.write", "file.delete",
        },
    },
    "viewer": {
        "description": "只读成员：只查，不执行/写入",
        "permissions": {"service.read", "agent.read", "task.read", "resource.read", "file.read"},
    },
    "service_runner": {
        "description": "服务账号默认角色：仅执行被授权的任务/工具/连接",
        "permissions": {
            "service.read", "tool.execute", "agent.run", "agent.read",
            "task.read", "task.run", "resource.read", "resource.connect", "file.read",
        },
    },
}


_SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS domains (
    id TEXT PRIMARY KEY, code TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'active',
    max_agents INTEGER NOT NULL DEFAULT 2, storage_quota_mb INTEGER NOT NULL DEFAULT 0,
    created REAL NOT NULL, updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY, username TEXT UNIQUE NOT NULL, email TEXT UNIQUE,
    password_hash TEXT, api_key_hash TEXT, display_name TEXT NOT NULL DEFAULT '',
    user_type TEXT NOT NULL DEFAULT 'person', status TEXT NOT NULL DEFAULT 'active',
    home_domain_id TEXT, mfa_enabled INTEGER NOT NULL DEFAULT 0,
    huawei_w3account TEXT,
    department TEXT NOT NULL DEFAULT '',
    failed_count INTEGER NOT NULL DEFAULT 0, locked_until REAL NOT NULL DEFAULT 0,
    created REAL NOT NULL, updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS roles (
    id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL, is_builtin INTEGER NOT NULL DEFAULT 0,
    description TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS permissions (
    id TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL, description TEXT NOT NULL DEFAULT '',
    label TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT 'builtin'
);
CREATE TABLE IF NOT EXISTS role_permissions (
    role_id TEXT NOT NULL, permission_id TEXT NOT NULL,
    PRIMARY KEY(role_id, permission_id)
);
CREATE TABLE IF NOT EXISTS user_domains (
    user_id TEXT NOT NULL, domain_id TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active',
    joined_at REAL NOT NULL, PRIMARY KEY(user_id, domain_id)
);
CREATE TABLE IF NOT EXISTS user_roles (
    id TEXT PRIMARY KEY, user_id TEXT NOT NULL, role_id TEXT NOT NULL,
    domain_id TEXT, group_id TEXT, granted_by TEXT, granted_at REAL NOT NULL,
    expires_at REAL, is_active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS user_permissions (
    id TEXT PRIMARY KEY, user_id TEXT NOT NULL, permission_id TEXT NOT NULL,
    domain_id TEXT, group_id TEXT, effect TEXT NOT NULL DEFAULT 'allow',
    granted_by TEXT, granted_at REAL NOT NULL, expires_at REAL, is_active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS role_group_permissions (
    role_id TEXT NOT NULL, group_id TEXT NOT NULL, permission_id TEXT NOT NULL,
    PRIMARY KEY(role_id, group_id, permission_id)
);
CREATE TABLE IF NOT EXISTS user_service_permissions (
    user_id TEXT NOT NULL, service_id TEXT NOT NULL, permission_id TEXT NOT NULL,
    granted_by TEXT, granted_at REAL NOT NULL,
    PRIMARY KEY(user_id, service_id, permission_id)
);
CREATE TABLE IF NOT EXISTS idp_group_mappings (
    id TEXT PRIMARY KEY, claim TEXT NOT NULL, match TEXT NOT NULL,
    role_id TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS groups (
    id TEXT PRIMARY KEY, domain_id TEXT, kind TEXT NOT NULL DEFAULT 'service',
    name TEXT NOT NULL, description TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS audit_log (
    id TEXT PRIMARY KEY, domain_id TEXT, user_id TEXT, trace_id TEXT,
    level TEXT NOT NULL DEFAULT 'gateway', action TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
    at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS services (
    id TEXT PRIMARY KEY, domain_id TEXT NOT NULL, group_id TEXT,
    name TEXT NOT NULL, transport TEXT NOT NULL DEFAULT 'remote',
    endpoint TEXT NOT NULL DEFAULT '', credential_ref TEXT,
    status TEXT NOT NULL DEFAULT 'active', description TEXT NOT NULL DEFAULT '',
    created REAL NOT NULL, updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS service_groups (
    service_id TEXT NOT NULL, group_id TEXT NOT NULL,
    PRIMARY KEY(service_id, group_id)
);
CREATE TABLE IF NOT EXISTS deployment_groups (
    deployment_id TEXT NOT NULL, group_id TEXT NOT NULL,
    PRIMARY KEY (deployment_id, group_id)
);
CREATE TABLE IF NOT EXISTS service_tools (
    id TEXT PRIMARY KEY, service_id TEXT NOT NULL, name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '', input_schema TEXT NOT NULL DEFAULT '{}',
    UNIQUE(service_id, name)
);
CREATE TABLE IF NOT EXISTS service_checks (
    id TEXT PRIMARY KEY, service_id TEXT NOT NULL,
    healthy INTEGER NOT NULL DEFAULT 0, latency REAL, checked_at REAL NOT NULL,
    error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS user_roles_user ON user_roles(user_id, is_active);
CREATE INDEX IF NOT EXISTS user_permissions_user ON user_permissions(user_id, is_active);
CREATE INDEX IF NOT EXISTS rgp_group ON role_group_permissions(group_id);
CREATE INDEX IF NOT EXISTS usp_user ON user_service_permissions(user_id);
CREATE INDEX IF NOT EXISTS idp_map_claim ON idp_group_mappings(claim);
CREATE INDEX IF NOT EXISTS audit_at ON audit_log(at);
CREATE INDEX IF NOT EXISTS services_domain ON services(domain_id);
CREATE INDEX IF NOT EXISTS service_tools_service ON service_tools(service_id);
CREATE INDEX IF NOT EXISTS service_groups_group ON service_groups(group_id);
CREATE INDEX IF NOT EXISTS deployment_groups_group ON deployment_groups(group_id);
CREATE INDEX IF NOT EXISTS service_checks_service ON service_checks(service_id);
"""


def _row(conn, table: str, pk: str) -> dict:
    row = conn.execute(f"SELECT * FROM {table} WHERE id=?", (pk,)).fetchone()
    if row is None:
        raise ValueError(f"不存在：{pk}")
    return dict(row)


class ControlStore:
    """治理面 SQLite 数据访问。所有方法返回纯 dict，不暴露连接。"""

    def __init__(self, root: Path):
        self.root = root
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = root / "control.sqlite"
        with self.connection() as conn:
            conn.executescript(_SCHEMA)
            self._migrate(conn)
        self._seed_builtins()

    def _migrate(self, conn):
        """增量迁移：为既有 control.sqlite 补列，避免 CREATE IF NOT EXISTS 不生效。

        唯一约束用独立索引而非列内 UNIQUE——SQLite 的 ``ALTER TABLE ADD COLUMN``
        不允许带 UNIQUE，且与内联约束等价。
        """
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(users)").fetchall()}
        if "huawei_w3account" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN huawei_w3account TEXT")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS users_w3account ON users(huawei_w3account)")
        if "department" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN department TEXT NOT NULL DEFAULT ''")
        # 服务 ↔ 组多对多：把旧的 services.group_id 回填到关联表（幂等）。
        conn.execute("INSERT OR IGNORE INTO service_groups(service_id, group_id)"
                     " SELECT id, group_id FROM services WHERE group_id IS NOT NULL")
        # 角色化授权：授权来源标记（manual | idp | system），只作审计标签，不参与对账。
        ur_cols = {row["name"] for row in conn.execute("PRAGMA table_info(user_roles)").fetchall()}
        if "source" not in ur_cols:
            conn.execute("ALTER TABLE user_roles ADD COLUMN source TEXT NOT NULL DEFAULT 'manual'")
        if "source_ref" not in ur_cols:
            conn.execute("ALTER TABLE user_roles ADD COLUMN source_ref TEXT")
        perm_cols = {row["name"] for row in conn.execute("PRAGMA table_info(permissions)").fetchall()}
        if "label" not in perm_cols:
            conn.execute("ALTER TABLE permissions ADD COLUMN label TEXT NOT NULL DEFAULT ''")
        if "source" not in perm_cols:
            conn.execute("ALTER TABLE permissions ADD COLUMN source TEXT NOT NULL DEFAULT 'builtin'")
        # 跨域分组：groups.domain_id 允许 NULL（SQLite 无法就地去掉 NOT NULL，重建表）。
        group_cols = {row["name"]: row for row in conn.execute("PRAGMA table_info(groups)").fetchall()}
        if "domain_id" in group_cols and group_cols["domain_id"]["notnull"]:
            conn.execute("ALTER TABLE groups RENAME TO groups_legacy")
            conn.execute("""
                CREATE TABLE groups (
                    id TEXT PRIMARY KEY, domain_id TEXT, kind TEXT NOT NULL DEFAULT 'service',
                    name TEXT NOT NULL, description TEXT NOT NULL DEFAULT ''
                )""")
            conn.execute("INSERT INTO groups(id,domain_id,kind,name,description)"
                         " SELECT id,domain_id,kind,name,description FROM groups_legacy")
            conn.execute("DROP TABLE groups_legacy")

    @contextmanager
    def connection(self):
        conn = sqlite3.connect(self.db, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ---- 初始化种子 ----
    def _seed_builtins(self):
        now = time.time()
        with self.connection() as conn:
            if conn.execute("SELECT count(*) FROM permissions").fetchone()[0] == 0:
                for name in BUILTIN_PERMISSIONS:
                    conn.execute("INSERT INTO permissions(id,name) VALUES(?,?)", (uuid.uuid4().hex, name))
            if conn.execute("SELECT count(*) FROM roles").fetchone()[0] == 0:
                for role_name, spec in BUILTIN_ROLES.items():
                    role_id = uuid.uuid4().hex
                    conn.execute("INSERT INTO roles(id,name,is_builtin,description) VALUES(?,?,1,?)",
                                 (role_id, role_name, spec["description"]))
                    for perm in spec["permissions"]:
                        prow = conn.execute("SELECT id FROM permissions WHERE name=?", (perm,)).fetchone()
                        if prow:
                            conn.execute("INSERT OR IGNORE INTO role_permissions(role_id,permission_id) VALUES(?,?)",
                                         (role_id, prow[0]))
            if conn.execute("SELECT count(*) FROM domains").fetchone()[0] == 0:
                conn.execute(
                    "INSERT INTO domains(id,code,name,description,status,max_agents,storage_quota_mb,created,updated)"
                    " VALUES(?,?,?,?,?,?,?,?,?)",
                    (uuid.uuid4().hex, "default", "默认域", "初始默认域", "active", 2, 0, now, now))
            self._add_new_builtin_permissions(conn)

    @staticmethod
    def _add_new_builtin_permissions(conn) -> None:
        """Upgrade: register builtin permissions introduced after first seeding.

        A permission that did not exist could not have been removed from a
        builtin role, so granting it to the roles whose spec lists it never
        overrides an administrator's decision.
        """
        known = {row[0] for row in conn.execute("SELECT name FROM permissions")}
        for name in BUILTIN_PERMISSIONS:
            if name in known:
                continue
            permission_id = uuid.uuid4().hex
            conn.execute("INSERT INTO permissions(id,name) VALUES(?,?)", (permission_id, name))
            for role_name, spec in BUILTIN_ROLES.items():
                if name not in spec["permissions"]:
                    continue
                role = conn.execute("SELECT id FROM roles WHERE name=? AND is_builtin=1", (role_name,)).fetchone()
                if role:
                    conn.execute("INSERT OR IGNORE INTO role_permissions(role_id,permission_id) VALUES(?,?)",
                                 (role[0], permission_id))

    # ---- 域 ----
    def create_domain(self, code: str, name: str, description: str = "", *, max_agents: int = 2,
                      storage_quota_mb: int = 0) -> dict:
        now = time.time()
        domain_id = uuid.uuid4().hex
        with self.connection() as conn:
            try:
                conn.execute(
                    "INSERT INTO domains(id,code,name,description,status,max_agents,storage_quota_mb,created,updated)"
                    " VALUES(?,?,?,?,?,?,?,?,?)",
                    (domain_id, code, name, description, "active", max_agents, storage_quota_mb, now, now))
            except sqlite3.IntegrityError:
                raise ValueError(f"域码已存在：{code}")
        return self.get_domain(domain_id)

    def list_domains(self) -> list[dict]:
        with self.connection() as conn:
            rows = conn.execute("SELECT * FROM domains ORDER BY created").fetchall()
        return [dict(r) for r in rows]

    def get_domain(self, domain_id: str) -> dict:
        with self.connection() as conn:
            return _row(conn, "domains", domain_id)

    def get_domain_by_code(self, code: str) -> dict:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM domains WHERE code=?", (code,)).fetchone()
        if row is None:
            raise ValueError(f"域不存在：{code}")
        return dict(row)

    def update_domain(self, domain_id: str, **fields) -> dict:
        allowed = {"name", "description", "status", "max_agents", "storage_quota_mb"}
        if not fields or set(fields) - allowed:
            raise ValueError("无效域字段")
        fields["updated"] = time.time()
        with self.connection() as conn:
            conn.execute(f"UPDATE domains SET {','.join(k + '=?' for k in fields)} WHERE id=?",
                         (*fields.values(), domain_id))
            return _row(conn, "domains", domain_id)

    # ---- 用户 ----
    def create_user(self, username: str, *, password: str | None = None, api_key: str | None = None,
                    email: str | None = None, display_name: str = "", user_type: str = "person",
                    home_domain_id: str | None = None, huawei_w3account: str | None = None,
                    department: str | None = None) -> dict:
        if user_type not in {"person", "service"}:
            raise ValueError("user_type 只支持 person / service")
        now = time.time()
        user_id = uuid.uuid4().hex
        with self.connection() as conn:
            try:
                conn.execute(
                    "INSERT INTO users(id,username,email,password_hash,api_key_hash,display_name,user_type,status,"
                    "home_domain_id,mfa_enabled,huawei_w3account,department,failed_count,locked_until,created,updated)"
                    " VALUES(?,?,?,?,?,?,?,?,?,0,?,?,0,0,?,?)",
                    (user_id, username, email, password, api_key, display_name, user_type, "active",
                     home_domain_id, huawei_w3account, department or "", now, now))
            except sqlite3.IntegrityError:
                raise ValueError(f"用户名、邮箱或工号已存在：{username}")
        return self.get_user(user_id)

    def list_users(self) -> list[dict]:
        with self.connection() as conn:
            rows = conn.execute("SELECT * FROM users ORDER BY created").fetchall()
        return [dict(r) for r in rows]

    def list_users_page(self, *, limit: int = 50, offset: int = 0, q: str = "",
                        domain_id: str | None = None, role_id: str | None = None,
                        domain_ids: list[str] | None = None
                        ) -> tuple[list[dict], int]:
        """分页 + 姓名/工号搜索 + 域/角色过滤；每项带角色与域成员，供成员授权页使用。

        ``domain_ids`` 是调用者可见域的上界（非平台管理员使用）；``domain_id``
        是额外筛选条件。两者同时存在时取交集。
        """
        clauses: list[str] = []
        params: list = []
        keyword = q.strip()
        if keyword:
            like = f"%{keyword}%"
            clauses.append("(u.username LIKE ? OR u.display_name LIKE ? OR u.huawei_w3account LIKE ?)")
            params.extend([like, like, like])
        if domain_id:
            clauses.append("EXISTS (SELECT 1 FROM user_domains ud"
                           " WHERE ud.user_id=u.id AND ud.domain_id=? AND ud.status='active')")
            params.append(domain_id)
        if domain_ids is not None:
            if not domain_ids:
                clauses.append("1=0")
            else:
                marks = ",".join("?" * len(domain_ids))
                clauses.append("EXISTS (SELECT 1 FROM user_domains ud"
                               f" WHERE ud.user_id=u.id AND ud.status='active'"
                               f" AND ud.domain_id IN ({marks}))")
                params.extend(domain_ids)
        if role_id:
            clauses.append("EXISTS (SELECT 1 FROM user_roles ur"
                           " WHERE ur.user_id=u.id AND ur.role_id=? AND ur.is_active=1)")
            params.append(role_id)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        with self.connection() as conn:
            total = conn.execute("SELECT COUNT(*) FROM users u" + where, params).fetchone()[0]
            rows = conn.execute(
                "SELECT u.* FROM users u" + where +
                " ORDER BY COALESCE(NULLIF(u.display_name,''), u.username), u.username LIMIT ? OFFSET ?",
                (*params, limit, offset)).fetchall()
            users = [dict(row) for row in rows]
            ids = [user["id"] for user in users]
            roles: dict[str, list[dict]] = {}
            domains: dict[str, list[str]] = {}
            if ids:
                marks = ",".join("?" * len(ids))
                for row in conn.execute(
                        f"SELECT ur.user_id, ur.role_id, r.name, ur.source, ur.source_ref FROM user_roles ur"
                        f" JOIN roles r ON r.id=ur.role_id"
                        f" WHERE ur.is_active=1 AND ur.user_id IN ({marks}) ORDER BY r.name", ids):
                    roles.setdefault(row[0], []).append(
                        {"role_id": row[1], "name": row[2], "source": row[3], "source_ref": row[4]})
                for row in conn.execute(
                        f"SELECT user_id, domain_id FROM user_domains"
                        f" WHERE status='active' AND user_id IN ({marks})", ids):
                    domains.setdefault(row[0], []).append(row[1])
            for user in users:
                user["roles"] = roles.get(user["id"], [])
                user["domain_ids"] = domains.get(user["id"], [])
        return users, total

    def set_user_roles(self, user_id: str, role_ids: list[str], *,
                       granted_by: str | None = None) -> list[str]:
        """幂等集合写入：只管理手工授权（``source='manual'``）。

        基线 ``viewer``（``source='system'``）与 IdP 映射角色（``source='idp'``）都由
        系统维护，这里只增删管理员手工分配的角色，避免整集合写入时把它们误停用。
        """
        self.get_user(user_id)
        desired = list(dict.fromkeys(role_ids))
        for role_id in desired:
            self.get_role(role_id)
        current = {grant["role_id"] for grant in self.list_user_roles(user_id)
                   if grant.get("source") == "manual"}
        now = time.time()
        with self.connection() as conn:
            for role_id in desired:
                if role_id not in current:
                    conn.execute(
                        "INSERT INTO user_roles(id,user_id,role_id,granted_by,granted_at,is_active,source)"
                        " VALUES(?,?,?,?,?,1,'manual')",
                        (uuid.uuid4().hex, user_id, role_id, granted_by, now))
            for role_id in current - set(desired):
                conn.execute("UPDATE user_roles SET is_active=0"
                             " WHERE user_id=? AND role_id=? AND is_active=1 AND source='manual'",
                             (user_id, role_id))
        return sorted(set(desired))

    def set_user_domains(self, user_id: str, domain_ids: list[str]) -> list[str]:
        """幂等集合写入域成员关系；归属域被移除时回落到剩余的第一个域。"""
        user = self.get_user(user_id)
        desired = list(dict.fromkeys(domain_ids))
        for domain_id in desired:
            self.get_domain(domain_id)
        current = {row["domain_id"] for row in self.list_memberships(user_id)}
        joined_at = time.time()
        with self.connection() as conn:
            for domain_id in desired:
                if domain_id not in current:
                    conn.execute("INSERT OR IGNORE INTO user_domains(user_id,domain_id,status,joined_at)"
                                 " VALUES(?,?,?,?)", (user_id, domain_id, "active", joined_at))
            for domain_id in current - set(desired):
                conn.execute("DELETE FROM user_domains WHERE user_id=? AND domain_id=?",
                             (user_id, domain_id))
            if user.get("home_domain_id") not in desired:
                conn.execute("UPDATE users SET home_domain_id=? WHERE id=?",
                             (desired[0] if desired else None, user_id))
        return sorted(set(desired))

    def get_user(self, user_id: str) -> dict:
        with self.connection() as conn:
            return _row(conn, "users", user_id)

    def get_user_by_username(self, username: str) -> dict | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        return dict(row) if row else None

    def get_user_by_api_key_hash(self, key_hash: str) -> dict | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM users WHERE api_key_hash=?", (key_hash,)).fetchone()
        return dict(row) if row else None

    def get_user_by_w3account(self, w3account: str) -> dict | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM users WHERE huawei_w3account=?", (w3account,)).fetchone()
        return dict(row) if row else None

    def update_user(self, user_id: str, **fields) -> dict:
        allowed = {"display_name", "status", "email", "home_domain_id", "password_hash",
                   "huawei_w3account", "department", "failed_count", "locked_until"}
        if not fields or set(fields) - allowed:
            raise ValueError("无效用户字段")
        fields["updated"] = time.time()
        with self.connection() as conn:
            conn.execute(f"UPDATE users SET {','.join(k + '=?' for k in fields)} WHERE id=?",
                         (*fields.values(), user_id))
            return _row(conn, "users", user_id)

    # ---- 角色 / 权限 ----
    @staticmethod
    def _role_group_ids(conn, role_id: str) -> list[str]:
        rows = conn.execute(
            "SELECT DISTINCT group_id FROM role_group_permissions WHERE role_id=? ORDER BY group_id",
            (role_id,)).fetchall()
        return [row[0] for row in rows]

    def list_roles(self) -> list[dict]:
        with self.connection() as conn:
            rows = conn.execute("SELECT * FROM roles ORDER BY is_builtin DESC, name").fetchall()
            roles = []
            for r in rows:
                item = dict(r)
                perms = conn.execute(
                    "SELECT p.name FROM permissions p JOIN role_permissions rp ON rp.permission_id=p.id"
                    " WHERE rp.role_id=?", (r["id"],)).fetchall()
                item["permissions"] = [p[0] for p in perms]
                item["group_ids"] = self._role_group_ids(conn, r["id"])
                roles.append(item)
        return roles

    def get_role(self, role_id: str) -> dict:
        with self.connection() as conn:
            role = _row(conn, "roles", role_id)
            perms = conn.execute(
                "SELECT p.name FROM permissions p JOIN role_permissions rp ON rp.permission_id=p.id"
                " WHERE rp.role_id=?", (role_id,)).fetchall()
            role["permissions"] = [p[0] for p in perms]
            role["group_ids"] = self._role_group_ids(conn, role_id)
            return role

    def get_role_by_name(self, name: str) -> dict:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM roles WHERE name=?", (name,)).fetchone()
        if row is None:
            raise ValueError(f"角色不存在：{name}")
        return self.get_role(row["id"])

    def _expand_group_ids(self, group_ids: list[str]) -> list[tuple[str, str]]:
        """组开关 → 组内权限。服务组给 read+execute，Agent 组给 read+run。"""
        expanded: list[tuple[str, str]] = []
        for group_id in group_ids:
            group = self.get_group(group_id)
            names = SERVICE_GROUP_PERMISSIONS if group["kind"] == "service" else AGENT_GROUP_PERMISSIONS
            expanded.extend((group_id, name) for name in sorted(names))
        return expanded

    def create_role(self, name: str, description: str = "", permissions: list[str] | None = None,
                    group_ids: list[str] | None = None) -> dict:
        unknown = set(permissions or []) - set(BUILTIN_PERMISSIONS)
        if unknown:
            raise ValueError(f"未知权限：{', '.join(sorted(unknown))}")
        expanded = self._expand_group_ids(group_ids or [])
        role_id = uuid.uuid4().hex
        with self.connection() as conn:
            try:
                conn.execute("INSERT INTO roles(id,name,is_builtin,description) VALUES(?,?,0,?)",
                             (role_id, name, description))
            except sqlite3.IntegrityError:
                raise ValueError(f"角色已存在：{name}")
            for perm in permissions or []:
                prow = conn.execute("SELECT id FROM permissions WHERE name=?", (perm,)).fetchone()
                conn.execute("INSERT INTO role_permissions(role_id,permission_id) VALUES(?,?)", (role_id, prow[0]))
            for group_id, perm in expanded:
                prow = conn.execute("SELECT id FROM permissions WHERE name=?", (perm,)).fetchone()
                conn.execute("INSERT OR IGNORE INTO role_group_permissions(role_id,group_id,permission_id)"
                             " VALUES(?,?,?)", (role_id, group_id, prow[0]))
        return self.get_role(role_id)

    def update_role(self, role_id: str, *, description: str | None = None,
                    permissions: list[str] | None = None,
                    group_ids: list[str] | None = None) -> dict:
        """全量替换一个角色的权限；``group_ids`` 为当前勾选的服务/Agent 组集合。"""
        role = self.get_role(role_id)
        if role["is_builtin"] and (permissions is not None or group_ids is not None):
            raise ValueError("内置角色不可修改权限")
        unknown = set(permissions or []) - set(BUILTIN_PERMISSIONS)
        if unknown:
            raise ValueError(f"未知权限：{', '.join(sorted(unknown))}")
        expanded = self._expand_group_ids(group_ids) if group_ids is not None else []
        with self.connection() as conn:
            if description is not None:
                conn.execute("UPDATE roles SET description=? WHERE id=?", (description, role_id))
            if permissions is not None:
                conn.execute("DELETE FROM role_permissions WHERE role_id=?", (role_id,))
                for perm in permissions:
                    prow = conn.execute("SELECT id FROM permissions WHERE name=?", (perm,)).fetchone()
                    conn.execute("INSERT INTO role_permissions(role_id,permission_id) VALUES(?,?)", (role_id, prow[0]))
            if group_ids is not None:
                conn.execute("DELETE FROM role_group_permissions WHERE role_id=?", (role_id,))
                for group_id, perm in expanded:
                    prow = conn.execute("SELECT id FROM permissions WHERE name=?", (perm,)).fetchone()
                    conn.execute("INSERT OR IGNORE INTO role_group_permissions(role_id,group_id,permission_id)"
                                 " VALUES(?,?,?)", (role_id, group_id, prow[0]))
        return self.get_role(role_id)

    # ---- SSO 部门映射 ----
    def list_idp_group_mappings(self) -> list[dict]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT m.*, r.name AS role_name FROM idp_group_mappings m"
                " LEFT JOIN roles r ON r.id=m.role_id ORDER BY m.claim, m.match").fetchall()
        return [dict(row) for row in rows]

    def create_idp_group_mapping(self, claim: str, match: str, role_id: str) -> dict:
        self.get_role(role_id)
        match = match.strip()
        if not claim.strip() or not match:
            raise ValueError("claim 与部门名不能为空")
        mapping_id = uuid.uuid4().hex
        with self.connection() as conn:
            existing = conn.execute(
                "SELECT id FROM idp_group_mappings WHERE claim=? AND match=? AND role_id=?",
                (claim, match, role_id)).fetchone()
            if existing:
                raise ValueError("该部门到角色的映射已存在")
            conn.execute("INSERT INTO idp_group_mappings(id,claim,match,role_id,enabled,created)"
                         " VALUES(?,?,?,?,1,?)", (mapping_id, claim, match, role_id, time.time()))
        return next(item for item in self.list_idp_group_mappings() if item["id"] == mapping_id)

    def delete_idp_group_mapping(self, mapping_id: str) -> None:
        with self.connection() as conn:
            row = conn.execute("SELECT id FROM idp_group_mappings WHERE id=?", (mapping_id,)).fetchone()
            if row is None:
                raise ValueError("映射不存在")
            conn.execute("DELETE FROM idp_group_mappings WHERE id=?", (mapping_id,))

    def unmatched_departments(self, limit: int = 500) -> list[dict]:
        """最近首次登录里没有命中映射的部门，按出现次数聚合。"""
        counts: dict[str, int] = {}
        for row in self.list_audit(limit=limit):
            if row["action"] != "auth.oidc_provision":
                continue
            department = (row.get("detail") or {}).get("unmatched_department")
            if department:
                counts[department] = counts.get(department, 0) + 1
        return [{"department": name, "count": count}
                for name, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))]

    def list_known_departments(self) -> list[dict]:
        """现有成员里出现过的部门，按人数聚合，供 SSO 部门映射页列出可选部门。"""
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT department AS name, COUNT(*) AS count FROM users"
                " WHERE department IS NOT NULL AND department != ''"
                " GROUP BY department ORDER BY count DESC, name").fetchall()
        return [dict(row) for row in rows]

    def list_users_with_department(self, department: str | None = None) -> list[dict]:
        """按部门列出用户；``department=None`` 列出所有有部门的用户。"""
        with self.connection() as conn:
            if department is None:
                rows = conn.execute(
                    "SELECT * FROM users WHERE department IS NOT NULL AND department != ''"
                    " ORDER BY username").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM users WHERE department=? ORDER BY username",
                    (department,)).fetchall()
        return [dict(row) for row in rows]

    def list_users_with_w3account(self) -> list[dict]:
        """列出所有带工号（OSS 登录）的用户，供「刷新全部部门」批量重查。"""
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM users WHERE huawei_w3account IS NOT NULL AND huawei_w3account != ''"
                " ORDER BY username").fetchall()
        return [dict(row) for row in rows]

    def legacy_deny_grants(self) -> list[dict]:
        """v1 之前写入的 ``effect='deny'`` 直授；现在不再参与求值，供清理脚本导出。"""
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT up.id, u.username, p.name AS permission, up.domain_id, up.group_id,"
                " up.granted_at FROM user_permissions up"
                " JOIN users u ON u.id=up.user_id"
                " JOIN permissions p ON p.id=up.permission_id"
                " WHERE up.is_active=1 AND up.effect='deny'"
                " ORDER BY u.username, p.name").fetchall()
        return [dict(row) for row in rows]

    def legacy_permission_report(self) -> dict:
        """旧权限模型残留：迁移前 dry-run 使用；不自动修改数据。"""
        with self.connection() as conn:
            domain_grants = [dict(row) for row in conn.execute(
                "SELECT ur.id, u.username, r.name AS role_name, ur.domain_id"
                " FROM user_roles ur JOIN users u ON u.id=ur.user_id"
                " JOIN roles r ON r.id=ur.role_id"
                " WHERE ur.is_active=1 AND ur.domain_id IS NOT NULL"
                " ORDER BY u.username, r.name").fetchall()]
            group_role_grants = [dict(row) for row in conn.execute(
                "SELECT ur.id, u.username, r.name AS role_name, ur.group_id"
                " FROM user_roles ur JOIN users u ON u.id=ur.user_id"
                " JOIN roles r ON r.id=ur.role_id"
                " WHERE ur.is_active=1 AND ur.group_id IS NOT NULL"
                " ORDER BY u.username, r.name").fetchall()]
            group_direct = [dict(row) for row in conn.execute(
                "SELECT up.id, u.username, p.name AS permission, up.domain_id, up.group_id"
                " FROM user_permissions up JOIN users u ON u.id=up.user_id"
                " JOIN permissions p ON p.id=up.permission_id"
                " WHERE up.is_active=1 AND up.effect='allow' AND up.group_id IS NOT NULL"
                " ORDER BY u.username, p.name").fetchall()]
            duplicates = [dict(row) for row in conn.execute(
                "SELECT u.username, r.name AS role_name, COUNT(*) AS count"
                " FROM user_roles ur JOIN users u ON u.id=ur.user_id"
                " JOIN roles r ON r.id=ur.role_id"
                " WHERE ur.is_active=1 GROUP BY ur.user_id, ur.role_id"
                " HAVING COUNT(*) > 1 ORDER BY u.username, r.name").fetchall()]
        return {
            "legacy_domain_role_grants": domain_grants,
            "legacy_group_role_grants": group_role_grants,
            "legacy_group_direct_grants": group_direct,
            "duplicate_active_role_grants": duplicates,
            "deny_direct_grants": self.legacy_deny_grants(),
        }

    def role_usage(self, role_id: str) -> dict:
        """角色的引用计数：活跃用户授权与 SSO 映射。删除前必须为 0。"""
        with self.connection() as conn:
            users = conn.execute("SELECT COUNT(*) FROM user_roles WHERE role_id=? AND is_active=1",
                                 (role_id,)).fetchone()[0]
            mappings = conn.execute("SELECT COUNT(*) FROM idp_group_mappings WHERE role_id=?",
                                    (role_id,)).fetchone()[0]
        return {"users": users, "mappings": mappings}

    def delete_role(self, role_id: str) -> None:
        role = self.get_role(role_id)
        if role["is_builtin"]:
            raise ValueError("内置角色不可删除")
        usage = self.role_usage(role_id)
        if usage["users"]:
            raise ValueError(f"角色仍被 {usage['users']} 个用户持有，不能删除")
        if usage["mappings"]:
            raise ValueError(f"角色仍被 {usage['mappings']} 条 SSO 映射引用，不能删除")
        with self.connection() as conn:
            conn.execute("DELETE FROM role_permissions WHERE role_id=?", (role_id,))
            conn.execute("DELETE FROM role_group_permissions WHERE role_id=?", (role_id,))
            conn.execute("DELETE FROM roles WHERE id=?", (role_id,))

    def list_permissions(self) -> list[dict]:
        with self.connection() as conn:
            rows = conn.execute("SELECT * FROM permissions ORDER BY name").fetchall()
        return [dict(r) for r in rows]

    def register_package_permissions(self, package_id: str, custom: list[dict]) -> None:
        """注册包声明的自定义权限：按名称幂等 upsert label/description/source，不自动授予任何角色。"""
        source = f"package:{package_id}"
        with self.connection() as conn:
            for item in custom:
                name = item["name"]
                label = item.get("label", "")
                description = item.get("description", "")
                row = conn.execute("SELECT source FROM permissions WHERE name = ?", (name,)).fetchone()
                if row is None:
                    conn.execute(
                        "INSERT INTO permissions(id, name, label, description, source) VALUES(?, ?, ?, ?, ?)",
                        (uuid.uuid4().hex, name, label, description, source),
                    )
                elif row["source"] not in ("builtin", source):
                    raise ValueError(f"权限名 {name} 已由其他包注册：{row['source']}")
                else:
                    conn.execute(
                        "UPDATE permissions SET label = ?, description = ? WHERE name = ?",
                        (label, description, name),
                    )

    # ---- 组内角色权限 / 服务直授 ----
    def list_role_group_permissions(self, role_id: str) -> list[dict]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT rgp.group_id, p.name FROM role_group_permissions rgp"
                " JOIN permissions p ON p.id=rgp.permission_id"
                " WHERE rgp.role_id=? ORDER BY rgp.group_id, p.name", (role_id,)).fetchall()
        return [{"group_id": row[0], "permission": row[1]} for row in rows]

    def set_role_group_permissions(self, role_id: str, entries: dict[str, list[str]]) -> list[dict]:
        """全量替换某角色的组内权限；``entries`` = ``{group_id: [权限名]}``。"""
        self.get_role(role_id)
        resolved: list[tuple[str, str]] = []
        for group_id, names in entries.items():
            group = self.get_group(group_id)
            allowed = SERVICE_GROUP_PERMISSIONS if group["kind"] == "service" else AGENT_GROUP_PERMISSIONS
            for name in names:
                if name not in BUILTIN_PERMISSIONS:
                    raise ValueError(f"未知权限：{name}")
                if name not in allowed:
                    raise ValueError(f"权限 {name} 不能授予 {group['kind']} 组")
                resolved.append((group_id, name))
        with self.connection() as conn:
            conn.execute("DELETE FROM role_group_permissions WHERE role_id=?", (role_id,))
            for group_id, name in resolved:
                prow = conn.execute("SELECT id FROM permissions WHERE name=?", (name,)).fetchone()
                conn.execute("INSERT OR IGNORE INTO role_group_permissions(role_id,group_id,permission_id)"
                             " VALUES(?,?,?)", (role_id, group_id, prow[0]))
        return self.list_role_group_permissions(role_id)

    def role_group_permission_names(self, user_id: str) -> dict[str, set[str]]:
        """用户经角色获得的组内权限：``{group_id: {权限名}}``。

        含两路来源：新表 ``role_group_permissions``，以及旧授权记录 ``user_roles.group_id``
        （只映射资源类权限，后者在旧模型里只影响可见性、不进权限门）。
        """
        now = time.time()
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT rgp.group_id, p.name FROM user_roles ur"
                " JOIN role_group_permissions rgp ON rgp.role_id=ur.role_id"
                " JOIN permissions p ON p.id=rgp.permission_id"
                " WHERE ur.user_id=? AND ur.is_active=1 AND (ur.expires_at IS NULL OR ur.expires_at>?)"
                " UNION"
                " SELECT ur.group_id, p.name FROM user_roles ur"
                " JOIN role_permissions rp ON rp.role_id=ur.role_id"
                " JOIN permissions p ON p.id=rp.permission_id"
                " JOIN groups g ON g.id=ur.group_id"
                " WHERE ur.user_id=? AND ur.is_active=1 AND ur.group_id IS NOT NULL"
                " AND (ur.expires_at IS NULL OR ur.expires_at>?)"
                " AND ((g.kind='service' AND p.name IN (%s))"
                "      OR (g.kind='agent' AND p.name IN (%s)))"
                % (",".join("?" * len(SERVICE_GROUP_PERMISSIONS)),
                   ",".join("?" * len(AGENT_GROUP_PERMISSIONS))),
                (user_id, now, user_id, now,
                 *sorted(SERVICE_GROUP_PERMISSIONS), *sorted(AGENT_GROUP_PERMISSIONS))).fetchall()
        result: dict[str, set[str]] = {}
        for group_id, name in rows:
            result.setdefault(group_id, set()).add(name)
        return result

    def list_user_service_permissions(self, user_id: str) -> list[dict]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT usp.service_id, p.name, usp.granted_by, usp.granted_at"
                " FROM user_service_permissions usp"
                " JOIN permissions p ON p.id=usp.permission_id"
                " WHERE usp.user_id=? ORDER BY usp.service_id, p.name", (user_id,)).fetchall()
        return [{"service_id": row[0], "permission": row[1],
                 "granted_by": row[2], "granted_at": row[3]} for row in rows]

    def set_user_service_permissions(self, user_id: str, entries: dict[str, list[str]],
                                     granted_by: str | None = None) -> list[dict]:
        """全量替换某用户的个人直授；``entries`` = ``{service_id: [权限名]}``。"""
        self.get_user(user_id)
        resolved: list[tuple[str, str]] = []
        for service_id, names in entries.items():
            self.get_service(service_id)
            for name in names:
                if name not in BUILTIN_PERMISSIONS:
                    raise ValueError(f"未知权限：{name}")
                resolved.append((service_id, name))
        now = time.time()
        with self.connection() as conn:
            conn.execute("DELETE FROM user_service_permissions WHERE user_id=?", (user_id,))
            for service_id, name in resolved:
                prow = conn.execute("SELECT id FROM permissions WHERE name=?", (name,)).fetchone()
                conn.execute(
                    "INSERT OR IGNORE INTO user_service_permissions(user_id,service_id,permission_id,"
                    " granted_by,granted_at) VALUES(?,?,?,?,?)",
                    (user_id, service_id, prow[0], granted_by, now))
        return self.list_user_service_permissions(user_id)

    def service_permission_names(self, user_id: str) -> dict[str, set[str]]:
        """用户个人直授的服务权限：``{service_id: {权限名}}``。"""
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT usp.service_id, p.name FROM user_service_permissions usp"
                " JOIN permissions p ON p.id=usp.permission_id"
                " WHERE usp.user_id=?", (user_id,)).fetchall()
        result: dict[str, set[str]] = {}
        for service_id, name in rows:
            result.setdefault(service_id, set()).add(name)
        return result

    def coverage_group_ids(self, user_id: str, kind: str | None = None) -> set[str]:
        """用户拥有/覆盖的全部分组（角色组开关 ∪ 旧授权组），供 UI 聚合与部署可见性。

        注意：RBAC 求值的“收窄”只看 ``legacy_coverage_group_ids``，新角色组开关
        是纯加法；两者不能混用，否则加一个组会反而让用户失去其他资源。
        """
        now = time.time()
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT DISTINCT ur.group_id FROM user_roles ur"
                " JOIN groups g ON g.id=ur.group_id"
                " WHERE ur.user_id=? AND ur.is_active=1 AND ur.group_id IS NOT NULL"
                " AND (ur.expires_at IS NULL OR ur.expires_at>?) AND (? IS NULL OR g.kind=?)"
                " UNION"
                " SELECT DISTINCT up.group_id FROM user_permissions up"
                " JOIN groups g ON g.id=up.group_id"
                " WHERE up.user_id=? AND up.is_active=1 AND up.group_id IS NOT NULL"
                " AND (up.expires_at IS NULL OR up.expires_at>?) AND (? IS NULL OR g.kind=?)"
                " UNION"
                " SELECT DISTINCT rgp.group_id FROM user_roles ur"
                " JOIN role_group_permissions rgp ON rgp.role_id=ur.role_id"
                " JOIN groups g ON g.id=rgp.group_id"
                " WHERE ur.user_id=? AND ur.is_active=1 AND (ur.expires_at IS NULL OR ur.expires_at>?)"
                " AND (? IS NULL OR g.kind=?)",
                (user_id, now, kind, kind, user_id, now, kind, kind,
                 user_id, now, kind, kind)).fetchall()
        return {row[0] for row in rows if row[0]}

    def legacy_coverage_group_ids(self, user_id: str, kind: str | None = None) -> set[str]:
        """旧授权记录上的组收窄集合；新角色组不参与收窄。"""
        now = time.time()
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT DISTINCT ur.group_id FROM user_roles ur"
                " JOIN groups g ON g.id=ur.group_id"
                " WHERE ur.user_id=? AND ur.is_active=1 AND ur.group_id IS NOT NULL"
                " AND (ur.expires_at IS NULL OR ur.expires_at>?) AND (? IS NULL OR g.kind=?)"
                " UNION"
                " SELECT DISTINCT up.group_id FROM user_permissions up"
                " JOIN groups g ON g.id=up.group_id"
                " WHERE up.user_id=? AND up.is_active=1 AND up.group_id IS NOT NULL"
                " AND (up.expires_at IS NULL OR up.expires_at>?) AND (? IS NULL OR g.kind=?)",
                (user_id, now, kind, kind, user_id, now, kind, kind)).fetchall()
        return {row[0] for row in rows if row[0]}

    # ---- 分组 ----
    def create_group(self, domain_id: str | None, kind: str, name: str, description: str = "") -> dict:
        if kind not in {"service", "agent"}:
            raise ValueError("kind 只支持 service / agent（service 即网关/服务分组）")
        if domain_id is not None:
            self.get_domain(domain_id)
        group_id = uuid.uuid4().hex
        with self.connection() as conn:
            conn.execute("INSERT INTO groups(id,domain_id,kind,name,description) VALUES(?,?,?,?,?)",
                         (group_id, domain_id, kind, name, description))
        return self.get_group(group_id)

    def get_group(self, group_id: str) -> dict:
        with self.connection() as conn:
            return _row(conn, "groups", group_id)

    def list_groups(self, domain_id: str | None = None) -> list[dict]:
        with self.connection() as conn:
            if domain_id:
                # 跨域分组（domain_id IS NULL）对任何域都可见，但只能由平台管理员管理。
                rows = conn.execute(
                    "SELECT * FROM groups WHERE domain_id IS NULL OR domain_id=? ORDER BY domain_id, name",
                    (domain_id,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM groups ORDER BY domain_id, name").fetchall()
        return [dict(r) for r in rows]

    def user_granted_groups(self, user_id: str, kind: str | None = None) -> list[dict]:
        """用户被授予的分组（角色或直授挂在 group_id 上的并集）。"""
        now = time.time()
        with self.connection() as conn:
            role_ids = [r[0] for r in conn.execute(
                "SELECT DISTINCT ur.group_id FROM user_roles ur WHERE ur.user_id=? AND ur.is_active=1"
                " AND (ur.expires_at IS NULL OR ur.expires_at>?) AND ur.group_id IS NOT NULL",
                (user_id, now)).fetchall()]
            perm_ids = [r[0] for r in conn.execute(
                "SELECT DISTINCT up.group_id FROM user_permissions up WHERE up.user_id=? AND up.is_active=1"
                " AND (up.expires_at IS NULL OR up.expires_at>?) AND up.group_id IS NOT NULL",
                (user_id, now)).fetchall()]
        groups = []
        for group_id in sorted(set(role_ids + perm_ids)):
            try:
                group = self.get_group(group_id)
            except ValueError:
                continue
            if kind is None or group["kind"] == kind:
                groups.append(group)
        return groups

    def update_group(self, group_id: str, **fields) -> dict:
        allowed = {"name", "description"}
        if not fields or set(fields) - allowed:
            raise ValueError("无效分组字段")
        self.get_group(group_id)
        with self.connection() as conn:
            conn.execute(f"UPDATE groups SET {','.join(k + '=?' for k in fields)} WHERE id=?",
                         (*fields.values(), group_id))
        return self.get_group(group_id)

    def delete_group(self, group_id: str):
        """删除分组并回收其引用：服务回落到未分组（域内默认可见），指向它的
        授权记录一律失效（收窄不能因分组删除而意外放大成全域）。"""
        self.get_group(group_id)
        with self.connection() as conn:
            affected = [row[0] for row in conn.execute(
                "SELECT DISTINCT service_id FROM service_groups WHERE group_id=?", (group_id,))]
            conn.execute("DELETE FROM service_groups WHERE group_id=?", (group_id,))
            for service_id in affected:
                remaining = self._service_group_ids(conn, service_id)
                conn.execute("UPDATE services SET group_id=? WHERE id=?",
                             (remaining[0] if remaining else None, service_id))
            conn.execute("UPDATE user_roles SET is_active=0 WHERE group_id=?", (group_id,))
            conn.execute("UPDATE user_permissions SET is_active=0 WHERE group_id=?", (group_id,))
            conn.execute("DELETE FROM groups WHERE id=?", (group_id,))

    def services_in_group(self, group_id: str) -> list[dict]:
        self.get_group(group_id)
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT s.* FROM services s JOIN service_groups sg ON sg.service_id=s.id"
                " WHERE sg.group_id=? ORDER BY s.created", (group_id,)).fetchall()
        return [dict(r) for r in rows]

    # ---- 成员与授权 ----
    def add_membership(self, user_id: str, domain_id: str) -> dict:
        self.get_user(user_id)
        self.get_domain(domain_id)
        joined_at = time.time()
        with self.connection() as conn:
            conn.execute("INSERT OR IGNORE INTO user_domains(user_id,domain_id,status,joined_at) VALUES(?,?,?,?)",
                         (user_id, domain_id, "active", joined_at))
        return {"user_id": user_id, "domain_id": domain_id, "status": "active", "joined_at": joined_at}

    def remove_membership(self, user_id: str, domain_id: str):
        with self.connection() as conn:
            conn.execute("DELETE FROM user_domains WHERE user_id=? AND domain_id=?", (user_id, domain_id))

    def list_memberships(self, user_id: str) -> list[dict]:
        with self.connection() as conn:
            rows = conn.execute("SELECT * FROM user_domains WHERE user_id=? AND status='active'", (user_id,)).fetchall()
        return [dict(r) for r in rows]

    def grant_role(self, user_id: str, role_id: str, *, domain_id: str | None = None, group_id: str | None = None,
                   granted_by: str | None = None, expires_at: float | None = None,
                   source: str = "manual", source_ref: str | None = None) -> dict:
        self.get_user(user_id)
        self.get_role(role_id)
        grant_id = uuid.uuid4().hex
        with self.connection() as conn:
            conn.execute(
                "INSERT INTO user_roles(id,user_id,role_id,domain_id,group_id,granted_by,granted_at,"
                "expires_at,is_active,source,source_ref) VALUES(?,?,?,?,?,?,?,?,1,?,?)",
                (grant_id, user_id, role_id, domain_id, group_id, granted_by, time.time(),
                 expires_at, source, source_ref))
        with self.connection() as conn:
            return _row(conn, "user_roles", grant_id)

    def revoke_role(self, grant_id: str):
        with self.connection() as conn:
            conn.execute("UPDATE user_roles SET is_active=0 WHERE id=?", (grant_id,))

    def list_user_roles(self, user_id: str) -> list[dict]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT ur.*, r.name AS role_name FROM user_roles ur JOIN roles r ON r.id=ur.role_id"
                " WHERE ur.user_id=? AND ur.is_active=1 ORDER BY ur.granted_at", (user_id,)).fetchall()
        return [dict(r) for r in rows]

    def grant_permission(self, user_id: str, permission: str, *, domain_id: str | None = None,
                         group_id: str | None = None, effect: str = "allow", granted_by: str | None = None,
                         expires_at: float | None = None) -> dict:
        if effect not in {"allow", "deny"}:
            raise ValueError("effect 只支持 allow / deny")
        with self.connection() as conn:
            prow = conn.execute("SELECT id FROM permissions WHERE name=?", (permission,)).fetchone()
            if prow is None:
                raise ValueError(f"未知权限：{permission}")
            grant_id = uuid.uuid4().hex
            conn.execute(
                "INSERT INTO user_permissions(id,user_id,permission_id,domain_id,group_id,effect,granted_by,granted_at,expires_at,is_active)"
                " VALUES(?,?,?,?,?,?,?,?,?,1)",
                (grant_id, user_id, prow[0], domain_id, group_id, effect, granted_by, time.time(), expires_at))
            return _row(conn, "user_permissions", grant_id)

    def revoke_permission(self, grant_id: str):
        with self.connection() as conn:
            conn.execute("UPDATE user_permissions SET is_active=0 WHERE id=?", (grant_id,))

    def list_user_permissions(self, user_id: str) -> list[dict]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT up.*, p.name AS permission FROM user_permissions up JOIN permissions p ON p.id=up.permission_id"
                " WHERE up.user_id=? AND up.is_active=1 ORDER BY up.granted_at", (user_id,)).fetchall()
        return [dict(r) for r in rows]

    def get_role_grant(self, grant_id: str) -> dict:
        with self.connection() as conn:
            return _row(conn, "user_roles", grant_id)

    def get_permission_grant(self, grant_id: str) -> dict:
        with self.connection() as conn:
            return _row(conn, "user_permissions", grant_id)

    # ---- RBAC 求值 ----
    def role_permission_names(self, user_id: str, domain_id: str | None, group_id: str | None) -> set[str]:
        now = time.time()
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT p.name FROM user_roles ur"
                " JOIN roles r ON r.id=ur.role_id"
                " JOIN role_permissions rp ON rp.role_id=r.id"
                " JOIN permissions p ON p.id=rp.permission_id"
                " WHERE ur.user_id=? AND ur.is_active=1 AND (ur.expires_at IS NULL OR ur.expires_at>?)"
                " AND (ur.domain_id IS NULL OR ur.domain_id=?)"
                " AND (ur.group_id IS NULL OR ur.group_id=?)",
                (user_id, now, domain_id, group_id)).fetchall()
        return {r[0] for r in rows}

    def override_permission_names(self, user_id: str, domain_id: str | None, group_id: str | None) -> dict:
        now = time.time()
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT p.name, up.effect FROM user_permissions up JOIN permissions p ON p.id=up.permission_id"
                " WHERE up.user_id=? AND up.is_active=1 AND (up.expires_at IS NULL OR up.expires_at>?)"
                " AND (up.domain_id IS NULL OR up.domain_id=?)"
                " AND (up.group_id IS NULL OR up.group_id=?)",
                (user_id, now, domain_id, group_id)).fetchall()
        result = {"allow": set(), "deny": set()}
        for name, effect in rows:
            result[effect].add(name)
        return result

    # ---- 托管部署的分组（权限只加不减，未分组默认仅管理员可见） ----
    def deployment_group_ids(self, deployment_id: str) -> list[str]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT group_id FROM deployment_groups WHERE deployment_id=? ORDER BY group_id",
                (deployment_id,)).fetchall()
        return [row[0] for row in rows]

    def deployment_groups(self) -> list[dict]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT deployment_id, group_id FROM deployment_groups"
                " ORDER BY deployment_id, group_id").fetchall()
        return [{"deployment_id": row[0], "group_id": row[1]} for row in rows]

    def set_deployment_groups(self, deployment_id: str, group_ids: list[str]) -> list[str]:
        """全量替换一个托管部署的服务组归属。"""
        desired = list(dict.fromkeys(group_ids))
        for group_id in desired:
            group = self.get_group(group_id)
            if group["kind"] != "service":
                raise ValueError("托管部署只能加入 service 组")
        with self.connection() as conn:
            conn.execute("DELETE FROM deployment_groups WHERE deployment_id=?", (deployment_id,))
            for group_id in desired:
                conn.execute("INSERT INTO deployment_groups(deployment_id, group_id) VALUES(?,?)",
                             (deployment_id, group_id))
        return self.deployment_group_ids(deployment_id)

    # ---- 服务注册 ----
    def _service_group_ids(self, conn, service_id: str) -> list[str]:
        rows = conn.execute("SELECT group_id FROM service_groups WHERE service_id=? ORDER BY group_id",
                            (service_id,)).fetchall()
        return [row[0] for row in rows]

    def _normalize_service_groups(self, conn, service_id: str, group_ids: list[str]) -> list[str]:
        self.get_service(service_id)
        return list(dict.fromkeys(group_ids))

    def _validate_service_groups(self, domain_id: str, group_ids: list[str]) -> None:
        for group_id in group_ids:
            group = self.get_group(group_id)
            if group["kind"] != "service":
                raise ValueError("分组类型不是 service")
            if group["domain_id"] is not None and group["domain_id"] != domain_id:
                raise ValueError("分组不属于该域")

    def _set_service_groups(self, service_id: str, domain_id: str, group_ids: list[str]) -> None:
        self._validate_service_groups(domain_id, group_ids)
        with self.connection() as conn:
            conn.execute("DELETE FROM service_groups WHERE service_id=?", (service_id,))
            for group_id in group_ids:
                conn.execute("INSERT OR IGNORE INTO service_groups(service_id, group_id) VALUES(?,?)",
                             (service_id, group_id))
            # 兼容列：保留第一个组，供旧调用方/查询使用。
            conn.execute("UPDATE services SET group_id=? WHERE id=?",
                         (group_ids[0] if group_ids else None, service_id))

    def add_service_group(self, service_id: str, group_id: str) -> dict:
        service = self.get_service(service_id)
        self._validate_service_groups(service["domain_id"], [group_id])
        with self.connection() as conn:
            conn.execute("INSERT OR IGNORE INTO service_groups(service_id, group_id) VALUES(?,?)",
                         (service_id, group_id))
            if service.get("group_id") is None:
                conn.execute("UPDATE services SET group_id=? WHERE id=?", (group_id, service_id))
        return self.get_service(service_id)

    def remove_service_group(self, service_id: str, group_id: str) -> dict:
        with self.connection() as conn:
            conn.execute("DELETE FROM service_groups WHERE service_id=? AND group_id=?",
                         (service_id, group_id))
            remaining = self._service_group_ids(conn, service_id)
            conn.execute("UPDATE services SET group_id=? WHERE id=?",
                         (remaining[0] if remaining else None, service_id))
        return self.get_service(service_id)

    def create_service(self, domain_id: str, name: str, transport: str = "remote", endpoint: str = "",
                       *, group_id: str | None = None, group_ids: list[str] | None = None,
                       credential_ref: str | None = None, description: str = "") -> dict:
        if transport not in {"remote", "embedded"}:
            raise ValueError("transport 只支持 remote / embedded")
        self.get_domain(domain_id)
        groups = list(dict.fromkeys(([group_id] if group_id else []) + list(group_ids or [])))
        self._validate_service_groups(domain_id, groups)
        now = time.time()
        service_id = uuid.uuid4().hex
        with self.connection() as conn:
            conn.execute(
                "INSERT INTO services(id,domain_id,group_id,name,transport,endpoint,credential_ref,status,"
                "description,created,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (service_id, domain_id, groups[0] if groups else None, name, transport, endpoint,
                 credential_ref, "active", description, now, now))
            for value in groups:
                conn.execute("INSERT OR IGNORE INTO service_groups(service_id, group_id) VALUES(?,?)",
                             (service_id, value))
        return self.get_service(service_id)

    def list_services(self, domain_id: str | None = None) -> list[dict]:
        with self.connection() as conn:
            if domain_id:
                rows = conn.execute("SELECT * FROM services WHERE domain_id=? ORDER BY created", (domain_id,)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM services ORDER BY created").fetchall()
            services = [dict(row) for row in rows]
            grouped: dict[str, list[str]] = {}
            for row in conn.execute("SELECT service_id, group_id FROM service_groups ORDER BY group_id"):
                grouped.setdefault(row[0], []).append(row[1])
        for service in services:
            service["group_ids"] = grouped.get(service["id"], [])
        return services

    def get_service(self, service_id: str) -> dict:
        with self.connection() as conn:
            service = _row(conn, "services", service_id)
            service["group_ids"] = self._service_group_ids(conn, service_id)
            return service

    def get_service_by_name(self, domain_id: str, name: str) -> dict | None:
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM services WHERE domain_id=? AND name=?", (domain_id, name)).fetchone()
        return dict(row) if row else None

    def update_service(self, service_id: str, **fields) -> dict:
        allowed = {"name", "transport", "endpoint", "credential_ref", "group_id", "group_ids",
                   "status", "description"}
        if not fields or set(fields) - allowed:
            raise ValueError("无效服务字段")
        if "transport" in fields and fields["transport"] not in {"remote", "embedded"}:
            raise ValueError("transport 只支持 remote / embedded")
        service = self.get_service(service_id)
        groups = None
        if "group_ids" in fields:
            groups = list(dict.fromkeys(fields.pop("group_ids") or []))
        elif "group_id" in fields:
            value = fields.pop("group_id")
            groups = [value] if value else []
        if groups is not None:
            self._validate_service_groups(service["domain_id"], groups)
        fields["updated"] = time.time()
        with self.connection() as conn:
            if fields:
                conn.execute(f"UPDATE services SET {','.join(k + '=?' for k in fields)} WHERE id=?",
                             (*fields.values(), service_id))
            if groups is not None:
                conn.execute("DELETE FROM service_groups WHERE service_id=?", (service_id,))
                for group_id in groups:
                    conn.execute("INSERT OR IGNORE INTO service_groups(service_id, group_id) VALUES(?,?)",
                                 (service_id, group_id))
                conn.execute("UPDATE services SET group_id=? WHERE id=?",
                             (groups[0] if groups else None, service_id))
        return self.get_service(service_id)

    def delete_service(self, service_id: str):
        with self.connection() as conn:
            conn.execute("DELETE FROM service_tools WHERE service_id=?", (service_id,))
            conn.execute("DELETE FROM service_checks WHERE service_id=?", (service_id,))
            conn.execute("DELETE FROM service_groups WHERE service_id=?", (service_id,))
            conn.execute("DELETE FROM services WHERE id=?", (service_id,))

    def set_tools(self, service_id: str, tools: list[dict]):
        self.get_service(service_id)
        with self.connection() as conn:
            conn.execute("DELETE FROM service_tools WHERE service_id=?", (service_id,))
            for tool in tools:
                conn.execute(
                    "INSERT INTO service_tools(id,service_id,name,description,input_schema) VALUES(?,?,?,?,?)",
                    (uuid.uuid4().hex, service_id, tool["name"], tool.get("description", ""),
                     json.dumps(tool.get("input_schema") or {}, ensure_ascii=False)))

    def list_tools(self, service_id: str) -> list[dict]:
        with self.connection() as conn:
            rows = conn.execute("SELECT * FROM service_tools WHERE service_id=? ORDER BY name", (service_id,)).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            item["input_schema"] = json.loads(item["input_schema"]) if item["input_schema"] else {}
            out.append(item)
        return out

    def record_check(self, service_id: str, healthy: bool, latency: float | None, error: str = "") -> dict:
        check_id = uuid.uuid4().hex
        checked_at = time.time()
        with self.connection() as conn:
            conn.execute(
                "INSERT INTO service_checks(id,service_id,healthy,latency,checked_at,error) VALUES(?,?,?,?,?,?)",
                (check_id, service_id, 1 if healthy else 0, latency, checked_at, error))
        return {"id": check_id, "service_id": service_id, "healthy": healthy, "latency": latency,
                "checked_at": checked_at, "error": error}

    def list_checks(self, service_id: str, limit: int = 50) -> list[dict]:
        with self.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM service_checks WHERE service_id=? ORDER BY checked_at DESC LIMIT ?",
                (service_id, limit)).fetchall()
        return [dict(r) for r in rows]

    # ---- 审计 ----
    def audit(self, *, domain_id: str | None, user_id: str | None, trace_id: str | None, level: str,
              action: str, detail: dict | None = None):
        from ..chat_audit import insert  # local import keeps governance/store import-only
        with self.connection() as conn:
            insert(conn, action=action, domain_id=domain_id, user_id=user_id, trace_id=trace_id,
                   level=level, detail=detail or {})

    def list_audit(self, *, domain_id: str | None = None, user_id: str | None = None,
                   trace_id: str | None = None, limit: int = 100,
                   domain_ids: list[str] | None = None) -> list[dict]:
        clause, args = [], []
        for key, value in (("domain_id", domain_id), ("user_id", user_id), ("trace_id", trace_id)):
            if value is not None:
                clause.append(f"{key}=?")
                args.append(value)
        if domain_ids is not None:
            if not domain_ids:
                clause.append("1=0")
            else:
                marks = ",".join("?" * len(domain_ids))
                clause.append(f"domain_id IN ({marks})")
                args.extend(domain_ids)
        where = (" WHERE " + " AND ".join(clause)) if clause else ""
        args.append(limit)
        with self.connection() as conn:
            rows = conn.execute(f"SELECT * FROM audit_log{where} ORDER BY at DESC LIMIT ?", args).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            item["detail"] = json.loads(item["detail"]) if item["detail"] else {}
            out.append(item)
        return out
