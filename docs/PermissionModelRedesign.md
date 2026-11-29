# 权限模型重构设计：角色 · 服务组开关 · 幂等授权

> 状态：设计稿（待评审）
> 日期：2026-11-28
> 范围：治理层 RBAC（`src/agent_base/governance/*`、`src/agent_base/identity.py`）+ `/admin` 权限治理面
> 关联：`GOVERNANCE_DESIGN.md` §4.1、`docs/ServiceGatewayPermissions.md`、`docs/CHAT_MULTIUSER_DESIGN.md`

## 0. 摘要

把现在的「域 + 组」双重作用域 + `deny` 覆盖，收敛成一条主线：

- **角色是全局的权限模板**：一个角色 = 若干「平台/全局权限」+ 若干「服务组 / Agent 组开关（有/无）」。
- **域不再是授权维度**：它退化为两个属性——服务组的归属（`groups.domain_id`）和用户的成员关系（`user_domains`）。
- **个人例外只做加法**：直授是「用户 × 服务开关」，角色已覆盖的格子锁死，不存在 deny。
- **所有写入口改成幂等的整集合替换**（`PUT` + set-diff + `expected` 乐观锁），替代逐条 grant/revoke。
- **SSO 部门 → 角色映射**只用于首次建号（JIT 初始化），之后角色由管理员维护；只映射业务角色，管理角色必须由 admin 赋权。
- 管理面从「服务/Gateway 标签页里的一堆下拉框」拆成 4 个职责单一的页面。

这套模型满足的需求：同一用户可持多个角色、按域差异通过「单域角色」表达、个人例外可见但不可与角色来源打架。

---

## 1. 现状与问题

### 1.1 现状

| 维度 | 机制 | 位置 |
|---|---|---|
| 谁 | `user_roles(user_id, role_id, domain_id, group_id)` | `governance/store.py:102` |
| 什么 | `role_permissions(role_id, permission_id)`，22 个 `resource.action` | `governance/store.py:87` |
| 哪里 | 当前域（`X-Domain-Id`）+ 资源群组收窄 | `identity.py:172`、`rbac.py:11` |
| 例外 | `user_permissions(effect=allow/deny)` | `governance/store.py:107` |
| 资源 | `groups(kind=service\|agent)`、`services.group_id`、新增 `service_groups` 多对多 | `governance/store.py` |

求值链（v1）：`effective_permissions = 角色权限并集 ∪ 直授 allow`，没有 deny。

### 1.2 问题

1. **双重作用域叠加**。授权记录同时带 `domain_id` 和 `group_id`，读一条权限要过两层收窄，难解释也难排查。
2. **组级授权在权限门上不生效**。`identity.py:172` 调 `effective_permissions(user, domain)` 没传 `group_id`，而 `role_permission_names` 的 SQL 条件是 `(ur.group_id IS NULL OR ur.group_id=?)`，传 `None` 时等价于只取 `group_id IS NULL` 的记录。**组级角色授权实际只影响可见性（`service_visible`、`conversations.py:131`），不贡献权限门**。
3. **没有修改角色权限的接口**。只有 `GET/POST /api/v1/roles`（`governance/web.py:211-215`），`gov.update_role` 只在单测里被调用。
4. **deny 与「只能加」冲突**。直授 deny 与角色并集叠加后，权限来源不可解释。
5. **授权是逐条操作**。没有「把这个用户的角色改成什么样」的语义，改一次权限要撤销再授予。
6. **用户 ↔ 域成员关系没有 UI**。`users` 列表只展示 `home_domain_id`，`POST/DELETE /memberships` 存在但没人调用。

---

## 2. 目标模型

### 2.1 一句话

> 用户拿到角色的并集；角色在「全局」和「服务组/Agent 组」两个作用域上定义权限；个人直授只在角色没覆盖的地方追加，不能修改已覆盖的格子。

### 2.2 三个概念

| 概念 | 定义 | 管理页面 |
|---|---|---|
| 角色 | 全局权限模板。组件 = 全局权限集合 + (组, 权限) 集合 | 页面 1 |
| 服务组 | 一组服务的集合，带归属域（`NULL` = 跨域）。一个服务可以同时属于多个组 | 页面 2 |
| 授权 | 用户 ↔ 角色（多对多）；用户 ↔ 服务直授（稀疏例外） | 页面 3 / 4 |

域的作用：

- 服务组带 `domain_id` → 「角色覆盖了哪些域」可由组派生，不再单独存。
- `user_domains` 决定用户能切换到哪些域；**没有成员关系就进不去那个域**（`identity.py:164`）。

### 2.3 权限目录与分段

当前 22 个权限按作用域分四段：

| 段 | 权限 | 单元格形态 |
|---|---|---|
| 平台 | `system.manage` `domain.manage` `user.manage` `role.manage` `quota.manage` `audit.read` | 勾选（全局生效） |
| 全局资源 | `task.read/write/run`、`resource.read/write/connect`、`file.read/write/delete` | 勾选（暂全局，未来可分组） |
| 服务组 | `service.read` + `tool.execute` | 勾选（有/无） |
| Agent 组 | `agent.read` + `agent.run` | 勾选（有/无） |

**v1 只有「有权限 / 没有权限」二元语义**：

```python
SERVICE_GROUP_PERMISSIONS = {"service.read", "tool.execute"}
AGENT_GROUP_PERMISSIONS = {"agent.read", "agent.run"}
```

- 组开关只授予**使用能力**；`service.write` / `service.manage` / `agent.cancel` 属于管理动作，只能由管理员级角色（全局权限段）持有。
- DB 里仍存权限名，`effective = 权限名并集` 对全局和组是同一套逻辑；将来要加档位只是 UI 映射层的事，不用迁移。

---

## 3. 数据模型

### 3.1 新增表

```sql
-- 角色 × 组 × 权限（替代 role_permissions 的组内部分）
CREATE TABLE IF NOT EXISTS role_group_permissions (
    role_id       TEXT NOT NULL,
    group_id      TEXT NOT NULL,
    permission_id TEXT NOT NULL,
    PRIMARY KEY (role_id, group_id, permission_id)
);
CREATE INDEX IF NOT EXISTS rgp_group ON role_group_permissions(group_id);

-- 个人直授：用户 × 服务 × 权限（只加不减）
CREATE TABLE IF NOT EXISTS user_service_permissions (
    user_id       TEXT NOT NULL,
    service_id    TEXT NOT NULL,
    permission_id TEXT NOT NULL,
    granted_by    TEXT,
    granted_at    REAL NOT NULL,
    PRIMARY KEY (user_id, service_id, permission_id)
);
CREATE INDEX IF NOT EXISTS usp_user ON user_service_permissions(user_id);

-- SSO 部门 → 角色映射（仅首次建号时消费，见 §13）
CREATE TABLE IF NOT EXISTS idp_group_mappings (
    id        TEXT PRIMARY KEY,
    claim     TEXT NOT NULL,           -- 字段名，当前为 department
    match     TEXT NOT NULL,           -- 部门全名精确值，预留 '前缀/*'
    role_id   TEXT NOT NULL,
    enabled   INTEGER NOT NULL DEFAULT 1,
    created   REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idp_map_claim ON idp_group_mappings(claim);
```

新增列（加性，`ALTER TABLE`）：

```sql
ALTER TABLE user_roles ADD COLUMN source TEXT NOT NULL DEFAULT 'manual';   -- manual | idp | system
ALTER TABLE user_roles ADD COLUMN source_ref TEXT;                         -- 命中的 IdP 组值
```

`source` 只作标签与审计追溯，**不参与对账**（首次建号外的授权全部是 `manual`）。

### 3.2 保留但停止写入的字段

| 表.字段 | 处理 |
|---|---|
| `user_roles.domain_id` | 停止写入（一律 `NULL`）；列保留，便于回退 |
| `user_roles.group_id` | 停止写入（`NULL`）；组作用域改由 `role_group_permissions` 表达 |
| `user_permissions` | 保留表与 `/grants/permissions` 接口，不再提供 UI；存量另行迁移（见 §8） |
| `roles` | 保持全局，不加 `domain_id` |

**不做物理删列**：SQLite 删列要重建表（`groups` 已经踩过一次，`store.py:176`），收益不抵风险。

### 3.3 目标关系

```
users ──< user_roles >── roles ──< role_permissions >── permissions   (全局段)
                              └──< role_group_permissions >── groups ──< services
users ──< user_service_permissions >── services
users ──< user_domains >── domains
groups ── domain_id ──> domains
services >──< service_groups >──< groups   (一个服务可属多组)
```

---

## 4. 权限求值

### 4.1 算法

```
global_perms(u)            = ⋃ role_permissions(r),  r ∈ roles(u, active)
role_group_perms(u, g)     = ⋃ role_group_permissions(r, g),  r ∈ roles(u, active)
direct_service_perms(u, s) = ⋃ user_service_permissions(u, s)

can_global(u, p)           = p ∈ global_perms(u)
can_on_group(u, p, g)      = can_global(u, p) ∨ p ∈ role_group_perms(u, g)
can_on_service(u, p, s)    = can_global(u, p)
                           ∨ (s.group_id 非空 ∧ p ∈ role_group_perms(u, s.group_id))
                           ∨ p ∈ direct_service_perms(u, s)
can_on_agent(u, p, a)      = 同 can_on_service，用 a.group_id
```

要点：

- **直授只作用于单个服务**，不会因为服务在组里而扩散到同组其他服务。
- 没有 deny，没有减法。`user_permissions` 的 `deny` 行不参与求值（v1 已从代码移除减法）。
- 平台/权限管理员（`platform_admin`、bootstrap、`system`）短路为全权限。

### 4.2 Identity 改造

`identity.py:28` 的 `Identity` 增加两个只读映射：

```python
@dataclass(frozen=True)
class Identity:
    ...
    permissions: frozenset[str]                      # 全局段（含义不变）
    group_permissions: Mapping[str, frozenset[str]]  # group_id -> 组内权限
    service_permissions: Mapping[str, frozenset[str]]# service_id -> 直授权限

    def can(self, perm) -> bool:                     # 语义保持：只看全局
        return self.mode == "system" or perm in self.permissions

    def can_on_group(self, perm, group_id) -> bool:
        return self.can(perm) or perm in self.group_permissions.get(group_id, frozenset())

    def can_on_service(self, perm, service) -> bool:
        if self.can(perm):
            return True
        if perm in self.service_permissions.get(service["id"], frozenset()):
            return True
        group_id = service.get("group_id")
        return bool(group_id) and perm in self.group_permissions.get(group_id, frozenset())

    def can_on_agent(self, perm, agent) -> bool: ...
```

`_finish`（`identity.py:163`）里两次查询构建映射：

```sql
-- 角色组内权限
SELECT rgp.group_id, p.name
FROM user_roles ur
JOIN role_group_permissions rgp ON rgp.role_id = ur.role_id
JOIN permissions p ON p.id = rgp.permission_id
WHERE ur.user_id=? AND ur.is_active=1 AND (ur.expires_at IS NULL OR ur.expires_at>?);

-- 个人直授
SELECT usp.service_id, p.name
FROM user_service_permissions usp
JOIN permissions p ON p.id = usp.permission_id
WHERE usp.user_id=?;
```

`/api/v1/me` 同步返回这两个映射（前端按钮显隐要用）。规模 = 组数 × 权限数，可控。

### 4.3 授权门改造清单

**现状问题**：`permission("service.read")` 是全局门，组级授权的用户会被 403。必须按资源求值。

| 端点 | 现状 | 目标 |
|---|---|---|
| `GET /registry/services` | `permission("service.read")` + `visible()` | 去掉全局门，逐项 `can_on_service(read)` |
| `GET /registry/services/{id}` | `service.read` + `scoped_service` | `can_on_service(read)` |
| `POST /registry/services` | `service.write` 全局 | 全局 `service.write`，或目标组的 `write` |
| `PATCH /registry/services/{id}` | `service.write` 全局 | `can_on_service(write)` |
| `DELETE /registry/services/{id}` | `service.manage` 全局 | `can_on_service(manage)` |
| `PUT /{id}/tools` | `service.write` 全局 | `can_on_service(write)` |
| `POST /{id}/check`、`GET /{id}/server-json` | `service.read` 全局 | `can_on_service(read)` |
| `POST /gateway/call` | `authorize(tool.execute, domain, group)` | `can_on_service(tool.execute)` |
| `GET /agents` | `agent.read` 全局 | 逐项 `can_on_agent(read)`（`conversations.py:131` 已有先例，收敛成公共函数） |
| `GET /groups/{id}/members` | `service.read` 全局 | `can_on_group(read)` |
| 平台类端点 | 不变 | 不变 |

`service_visible()`（`governance/registry.py:109`）现在是可见性的唯一收敛点，改造后并入 `can_on_service`，避免两个判定函数各说各话。

---

## 5. 后端 API

### 5.1 角色

```
GET    /api/v1/roles
POST   /api/v1/roles
PATCH  /api/v1/roles/{role_id}      # 新增
DELETE /api/v1/roles/{role_id}      # 新增
```

`PATCH` 体（全量替换，单事务，只能改一个角色）：

```jsonc
{
  "description": "只读成员",
  "permissions": ["task.read", "audit.read"],   // 平台 + 全局资源段，全量
  "group_ids": ["g1", "g2"],                    // 组开关，全量；服务组→read+execute，Agent 组→read+run
  "expected": {                                 // 可选乐观锁（当前值）
    "permissions": ["task.read"],
    "group_ids": []
  }
}
```

规则：

- 内置角色（`is_builtin=1`）只允许改 `description`，权限不可改（沿用 `store.py:369` 的既有约束）。
- `expected` 与当前集合不一致 → `409 stale_write`，返回当前值。
- 未知权限名 / 未知组 → `400`。
- 写审计一条 `role.update`，`detail` 带 before/after 两个集合（不是 N 条增量）。

`GET /roles` 返回：

```jsonc
{
  "id": "...", "name": "viewer", "is_builtin": 1,
  "permissions": ["task.read"],
  "group_ids": ["g1"],
  "group_permissions": [{"group_id": "g1", "kind": "service",
                         "permissions": ["service.read","tool.execute"]}],
  "covered_domain_ids": ["..."]      // 派生：组归属域的并集，前端展示用
}
```

### 5.2 成员授权

```
GET /api/v1/users?limit=20&offset=0&q=&domain_id=&role_id=
PUT /api/v1/users/{user_id}/roles
PUT /api/v1/users/{user_id}/domains
```

`GET /users` 分页（当前是 `SELECT * FROM users`，无分页、无角色，`store.py:286`），并批量附带角色：

```sql
SELECT ur.user_id, r.id, r.name
FROM user_roles ur JOIN roles r ON r.id=ur.role_id
WHERE ur.user_id IN (...) AND ur.is_active=1;
```

查询约定：

- `q` 同时匹配 `display_name`、`username`、`huawei_w3account`（用户可能按姓名或工号找人）。
- 排序：`COALESCE(NULLIF(display_name,''), username)`，同名时以 `huawei_w3account`/`username` 兜底，保证分页稳定。
- 返回项必须含 `display_name`、`username`、`huawei_w3account`，前端才能拼出「姓名（工号）」，见 §6.7。

`GET /users` 返回 `{items, total, limit, offset}`；每项附带 `roles` 与 `domain_ids`。

`PUT /users/{id}/roles`（幂等 set-diff）：

```jsonc
{ "role_ids": ["r1", "r3"],
  "expected": ["r1"] }
```

- 缺的插入、多的 `is_active=0`、未变化的不动（保住 `granted_at/granted_by` 与 grant id）。
- 重新授予插新行，不复用历史行。
- 无差异 → 不写审计。
- `expected` 与当前 active 集合不一致 → `409`。
- 平台管理员用户的授权不可修改（`require_not_platform_admin`）。
- 不能修改自己的角色（`self_edit_forbidden`）。
- 目标集合或当前集合里出现管理员级角色时，只有平台管理员能操作。

`PUT /users/{id}/domains` 同样用 `{domain_ids, expected}` 全量替换；移除归属域时回落到剩余的第一个域。

### 5.3 个人直授

```
GET /api/v1/service-access?limit=20&offset=0&q=      # 矩阵数据：用户 × 服务状态
PUT /api/v1/users/{user_id}/service-permissions      # 整集合写入
```

`GET /service-access` 一次返回一页用户及其每个服务的状态：

```jsonc
{ "items": [{"user": {...}, "states": [
    {"service_id": "s1", "name": "S1", "group_id": "g1",
     "locked": true, "allowed": true, "direct": []}
  ]}],
  "services": [{"id": "s1", "name": "S1"}], "total": 42 }
```

`PUT` 体：

```jsonc
{ "service_ids": ["s2", "s3"],       // 期望拥有直授的服务
  "expected": ["s2"] }               // 当前直授集合，乐观锁
```

服务端规则：

- `locked = "service.read" ∈ (全局权限 ∪ 角色组内权限)`；锁定的服务收到写入 → `409 inherited_grant`，列出冲突服务。
- 非锁定服务勾选 = 授予 `service.read + tool.execute`（v1 二元）。
- 只接受加法；没有 `deny` 入口。
- 不能修改自己的直授；平台管理员用户的直授受保护。

### 5.4 错误码

| 码 | HTTP | 场景 |
|---|---|---|
| `stale_write` | 409 | `expected` 不匹配 |
| `inherited_grant` | 409 | 直授写入被角色覆盖的格子 |
| `role_in_use` | 409 | 删除仍有用户持有的角色 |
| `protected_principal` | 403 | 改平台管理员 / 改自己的角色 |
| `unknown_permission` | 400 | 权限名不存在 |

---

## 6. 前端

### 6.1 导航

保留 `/admin` 外壳与 `canAdmin` 判定（`AuthShell.jsx:197`），标签页改为：

```
管理权限 | 业务权限 | 服务与分组 | 成员授权 | 管理员赋权 | 直授例外 | 审计
```

- 「管理权限 / 业务权限」是角色矩阵拆出的两个子页：前者只放平台管理列，后者放任务/资源/文件 + 服务组/Agent 组，避免组多时列爆炸。
- 「管理员赋权」单独成页，**只有平台管理员可见**（前端按 `identity.platform_admin` 显隐，服务端在 `grant_role`/`revoke_role` 二次校验）。
- 该页只处理含任一 `*.manage` 的管理员级角色；业务角色仍走「成员授权」。

页面拆文件，避免 `AdminPage.jsx`（现 229 行，已混 4 个面板）继续膨胀：

```
frontend/src/admin/RoleMatrixPage.jsx
frontend/src/admin/ServiceGroupPage.jsx
frontend/src/admin/MemberGrantPage.jsx
frontend/src/admin/AdminGrantPage.jsx     # 仅平台管理员可见：授予/撤销管理员级角色
frontend/src/admin/DirectGrantPage.jsx
frontend/src/admin/AuditPage.jsx
frontend/src/admin/Matrix.jsx        # 通用矩阵：列分组 / 吸顶首列 / 冻结表头
frontend/src/admin/ConfirmDialog.jsx # 复用 .modal-overlay 样式
```

### 6.2 页面 1 · 角色权限矩阵

```
[新建角色] [复制角色]                       [搜索列] [仅显示已勾选]

┌──────────┬─ 平台 ──────────────┬─ 全局资源 ──────────┬─ 服务组 ────────────────┬─ Agent 组 ──┐
│ 角色      │ sys dom user role… │ task res file       │ 财务网关 销售网关 共享… │ 默认 Agent… │
├──────────┼────────────────────┼─────────────────────┼─────────────────────────┼─────────────┤
│ platform │ ☑   ☑   ☑    ☑     │ ☑   ☑   ☑           │ ☑         ☑        ☑    │ ☑           │
│ developer│ ☐   ☐   ☐    ☐     │ ☑   ☑   ☑           │ ☑         ☐        ☑    │ ☑           │
│ viewer   │ ☐   …              │                     │ ☑         —        ☑    │ ☐           │
└──────────┴────────────────────┴─────────────────────┴─────────────────────────┴─────────────┘
```

- 行 = 角色，列 = 权限（平台/全局资源，勾选）或组（服务组/Agent 组，勾选即有使用权限）。
- 组开关 = `service.read + tool.execute`（服务组）/ `agent.read + agent.run`（Agent 组）；管理动作不在组开关里。
- 列分组来自「服务组」和「Agent 组」列表，按 `domain_id` 再分子标题（域的信息以分组标题呈现，不再是一条授权记录）。
- 首列吸顶、表头吸顶、横向滚动；列多时提供「只看已勾」与列搜索。
- 内置角色整行只读 + 锁图标。
- **保存粒度 = 单行**：点行尾「保存」→ 确认框。
- 确认框内容：`新增 N 项 / 移除 M 项`，逐条列出，高亮危险权限（`system.manage`/`role.manage`/`user.manage`/`domain.manage`/`quota.manage`）；移除项提示「持有该角色的用户将立即失去对应能力」。
- 保存成功后就地更新行状态；409 时提示并刷新。

### 6.3 页面 2 · 服务与分组

- 主表：`服务 | 所属组 | 域 | 传输 | 状态 | 操作`。所属组是单值下拉，改完即存（`PATCH /registry/services/{id}`）。
- 侧栏：分组列表（名称、kind、域/跨域、成员数），支持新建/删除；跨域分组仅平台管理员可建（沿用 `require_group_scope`）。
- **服务视图是二维表**：行=服务、列=服务组，勾选只是草稿；点该行「保存」并在确认框确认后才提交 `group_ids`（可多选）。
- Agent 视图仍是单组下拉（`repositories.group_id` 未改）。

### 6.4 页面 3 · 成员授权

列表（分页 + 搜索 + 筛选）：

```
[搜索姓名 / 工号] [域▾] [角色▾] [状态▾]              每页 [20▾]

┌──────────────┬──────────────────────────────┬──────┬────┐
│ 用户          │ 角色                          │ 状态 │    │
├──────────────┼──────────────────────────────┼──────┼────┤
│ 王伟          │ developer · 财务域  viewer    │ 正常 │ ⋯  │
│ w000001      │ +2                            │      │    │
└──────────────┴──────────────────────────────┴──────┴────┘
                                             ‹ 1 2 3 ›
```

- 3 列；「用户」单元格两行：姓名（主）+ 工号（次，等宽小字），见 §6.7。
- 角色 chips 超过 3 个显示 `+N`；行点击开抽屉。
- 抽屉：
  1. 基本信息（只读，顶部显示「王伟 · w000001」）
  2. **域成员**多选（`user_domains`）——没有成员关系，授了角色也进不去那个域
  3. **角色**多选：按内置/自定义分组，每项显示覆盖域与权限摘要
  4. 有效期（可选，`expires_at`）
  5. **有效权限汇总**：并集结果 + 每项来源角色（多角色并集是这套模型唯一的放大器，必须可见）
  6. 保存 → `PUT`；409 提示刷新

### 6.5 页面 4 · 直授例外

- 行 = 用户（分页，同样按「姓名 + 工号」两行展示），列 = 服务，单元格 = 勾选（有/无）。
- 角色已覆盖的格子：置灰 + 锁图标 + `title` 说明来源角色，**不可编辑**。
- 只有「角色完全没覆盖的服务」可写。
- 保存粒度 = 单行 → `PUT /users/{id}/service-permissions`。
- 顶部筛选：按姓名/工号搜索、按服务搜索。

### 6.6 公共组件

- `Matrix`：`{ columns: [{key, label, group, sub}] , rows, renderCell, stickyFirst }`，页面 1/4 共用。
- `ConfirmDialog`：复用 `style.css` 的 `.modal-overlay`；支持危险项高亮与逐条列表。
- `UserLabel`：统一渲染「姓名 + 工号」，所有选择器/下拉/审计行复用。
- 前端权限判定沿用 `identity.can(...)`，新增 `identity.canService(service, perm)`。

### 6.7 用户显示规范（全局）

```
姓名                  ← u.display_name，空时回落工号
工号                  ← u.huawei_w3account || u.username，等宽小字
```

- **工号永远不用 `username` 单独判断**：冲突回落账号是 `w000001@oss`，那不是工号。
- 下拉选择器（授权对象、审计筛选）显示 `王伟（w000001）`，避免同名混淆。
- 表格行显示两行（姓名在上、工号在下），保持列数不变。
- 搜索框同时匹配姓名与工号；排序以姓名为主、工号兜底。
- 应用位置：成员授权列表、直授矩阵行首、角色详情「谁拥有该角色」、审计日志操作者、邀请/建号结果。

---

## 7. 安全护栏

| 护栏 | 位置 |
|---|---|
| 平台管理员授权不可改 | `web.py:353` `require_not_platform_admin`（判断条件改为按角色名，不依赖 `domain_id`） |
| 不能改自己的角色 | 新增，`PUT /users/{id}/roles` 校验 `user_id != actor`（或仅允许移除最后一个管理角色时拒绝） |
| `platform_admin` 不可分配 | 角色列表接口标记 `assignable: false`，`PUT` 服务端拒绝 |
| 内置角色权限只读 | `store.py:369` 既有约束 |
| 跨域分组仅平台管理员 | `web.py:220` `require_group_scope` |
| 直授格子服务端锁定 | §5.3，不能只靠前端灰掉 |
| 所有写操作审计 before/after | `service.py` 各 `*_update` 方法 |
| 角色被引用时禁止删除 | 新增 `role_in_use` |

---

## 8. 迁移

顺序执行，每步可回滚（先备份 `control.sqlite`）：

1. **备份**：`sqlite3 control.sqlite ".backup control.sqlite.bak"`。
2. **建新表**：`role_group_permissions`、`user_service_permissions`（`_migrate` 里 `CREATE TABLE IF NOT EXISTS`）。
3. **审计域级授权**（提权风险点）：
   ```sql
   SELECT user_id, role_id, domain_id FROM user_roles
   WHERE is_active=1 AND domain_id IS NOT NULL;
   ```
   逐条判断角色覆盖的组是否都在该域内：是 → `domain_id = NULL`；否 → 建该域专用角色副本后再转。**不要无脑置 NULL。**
4. **迁移 `user_permissions`**：
   - `effect='allow'` 且带 `group_id` → 展开为该组内每个服务的 `user_service_permissions`；
   - `effect='allow'` 且只有 `domain_id` → 展开为该域内服务（需人工确认数量级）；
   - `effect='deny'` → **不自动删除**，导出清单交人工处理（删除 deny 等于提权）。
5. **清理重复授权**：
   ```sql
   SELECT user_id, role_id, COUNT(*) FROM user_roles
   WHERE is_active=1 GROUP BY user_id, role_id HAVING COUNT(*)>1;
   ```
   每组保留最早一条，其余 `is_active=0`。
6. **改写入路径**：`grant_role`/`grant_permission` 写 `NULL` 域；新增 `PUT` 接口后旧接口保留。
7. **回归**：`test_governance.py`、`test_admin_grants.py`、`test_admin_services.py`、`test_mcp_d4.py`、`test_gateway.py` 全绿。

---

## 9. 实施阶段

| 阶段 | 内容 | 可独立上线 | 验收 |
|---|---|---|---|
| P0 ✅ | 新表 + 迁移 + `Identity` 映射 + `can_on_*` + 端点改造（无 UI） | 已落地（2026-11-28），偏差见 §14.2 | 单测：组级授权用户能过 `service.read`；越组 403 |
| P1 ✅ | `PATCH/DELETE /roles` + 页面 1 角色矩阵 + 管理员赋权页 | 已落地（2026-11-28） | 改一个角色权限，持有者下一次请求生效 |
| P2 ✅ | 页面 2 服务与分组 + 改组 | 已落地（2026-11-28） | 服务换组后可见性立即变化 |
| P3 ✅ | `GET /users` 分页 + `PUT /users/{id}/roles` + `PUT /users/{id}/domains` + 页面 3 | 已落地（2026-11-28） | 分页、搜索、多角色并集正确；409 生效 |
| P4 ✅ | `GET /service-access` + `PUT /users/{id}/service-permissions` + 页面 4 | 已落地（2026-11-28） | 继承格服务端拒绝 |
| P5 ✅ | SSO 部门映射：表 + 首次建号解析 + 管理员赋权页区块（§13） | 已落地（2026-11-28） | 新账号按部门拿到角色；未命中回落默认角色 |
| P6 ✅ | 删旧 grant UI、文档、存量清理 | 已落地（2026-11-28） | 全量回归 |
| P7 ✅ | 服务 ↔ 组改为多对多（`service_groups`） | 已落地（2026-11-28） | 服务可属多组；任一组授权即生效 |

**P0 是关键路径**：求值语义变了，但没有新表数据时结果与今天一致，可以安全先合。

---

## 10. 测试计划

新增/修改：

- `tests/test_governance.py`：并集求值、`can_on_service`、无 deny、组级门。
- `tests/test_admin_roles.py`（新）：`PATCH /roles` 全量替换、内置只读、409 `stale_write`、审计 before/after。
- `tests/test_admin_grants.py`：`PUT /users/{id}/roles` 幂等、set-diff、`granted_at` 保留、409。
- `tests/test_admin_services.py`：组级可见性 + 组级权限门（现有用例只覆盖可见性）。
- `tests/test_admin_direct.py`（新）：直授锁定、409 `inherited_grant`、只加不减。
- `tests/test_web_auth.py`：`/me` 返回两个新映射。
- `frontend/tests/admin.spec.js`（新）：矩阵渲染、确认框、锁定格、分页。
- `tests/e2e/`：沿用现有 seed，补一条「组级授权 → 调用服务成功」的端到端。

---

## 11. 风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| 权限门从全局改成按资源，回归面覆盖所有服务端点 | 高 | P0 单独合入 + 逐端点用例；旧行为等价 |
| 去掉 deny | 中 | 需求已确认「只加不减」；文档明确写死 |
| 角色数随「域 × 人设」膨胀 | 中 | 「复制角色」+ 角色列表显示覆盖域 |
| 直授行在角色变化后「复活」 | 中 | 角色保存确认框列出「将影响 N 条直授」 |
| 域级授权转 NULL 导致提权 | 高 | §8 第 3 步强制人工审计 |
| 前端 `can()` 缓存与服务端不一致 | 低 | 保存后提示刷新；`/me` 带新映射 |
| SSO 只映射一次 → 换岗/离组不自动生效 | 中 | 运维文档写明；账号停用是离职的唯一收口；「未匹配组」清单兜底 |
| IdP 部门为扁平名、无稳定 ID → 改名即失配 | 中 | 「未匹配部门」清单兜底；映射表展示原值；后续若 IdP 提供稳定编码再加列 |

---

## 12. 待确认

1. **`task/resource/file` 暂无分组**：先放在「全局资源」段，还是引入通用资源分组？（建议先全局，留列分组位）
2. **平台级个人例外**要不要 UI？（当前方案不提供，需要时用角色）
3. **直授格子**是「完全不可改」还是「不可降、可升」？（当前按完全锁死设计）
4. **内置角色**是否保持只读？（现有约束是只读，管理员需自建角色）
5. **角色删除**：有引用时禁止（建议）还是级联撤销？
6. ~~一个服务多组是否需要？~~ 已确认需要，P7 改为 `service_groups` 多对多。
7. **IdP 来源字段**：已确认为 `department`（单值扁平部门名），无 groups 数组；显示名用 `name`、工号作 ID，见 §13.3.4 与 §6.7。

---

## 13. SSO 自动授权（首次建号映射）

### 13.1 定位

登录即分配（JIT provisioning）的**一次性初始化**，不是持续同步：

- 只在**首次自动建号**时解析 IdP 部门，按映射授予角色。
- 之后登录不再改动角色。换岗、离组、离职必须由管理员改角色或停用账号。
- 映射表变更只影响之后的新账号；存量用户不回填（可提供一次性「按当前映射回填」管理操作，复用同一解析函数）。

### 13.2 决定

| 项 | 决定 |
|---|---|
| 触发时机 | 仅首次建号（`_auto_provision`） |
| 来源字段 | **`department`（已确认，单值扁平部门名）** |
| 可映射角色 | **仅业务角色**；管理角色必须由 admin 手工赋权 |
| 未命中 / 取不到字段 | 回落可配置默认角色（现为 `viewer`），不阻断登录 |
| 命中多个映射 | 一个部门可映射多个角色，取并集（一个用户只有一个部门） |

「管理角色」判定用权限集合，而不是维护白名单：

```python
ADMIN_PERMISSIONS = {"system.manage", "domain.manage", "user.manage",
                     "role.manage", "quota.manage"}

def mappable(role) -> bool:
    return not (set(role["permissions"]) & ADMIN_PERMISSIONS)
```

自定义角色同样受约束，不需要额外的「可映射」标记列。`audit.read` 允许映射，但界面标黄提示。

### 13.3 已确认的身份契约

内网 userinfo 返回：

```json
{"w3account": "w000001", "department": "平台部", "region": "y", "name": "王伟"}
```

由此确定三件事：

- **没有 groups 数组，也没有稳定 ID**：部门就是一个扁平显示名（`平台部`）。映射键 = `department`，精确匹配。
- **一个用户只属于一个部门**：不存在「多组取并集」。一个部门可以映射多个角色，用户拿到的是该部门的角色集合。
- **无需追加 scope**：`openid profile` 已够用，`browser_login.py:103` 不动。

#### 13.3.1 现存 bug：字段名不匹配

`browser_login.py:161` 读的是 `departmentPath`，真实返回是 `department`，所以**部门目前恒为空**（审计里的 `department` 一直写空串）。`mocks/oss.py:212` 也返回 `departmentPath`，测试因此一直是绿的，掩盖了这个问题。

修复（保留旧名回落，兼容其他环境）：

```python
department = userinfo.get("department") or userinfo.get("departmentPath") or ""
```

`mocks/oss.py` 要改成返回真实契约（`department` + `name`），否则测试继续测一个不存在的字段。

#### 13.3.2 身份透传

`resolve()` 把 userinfo 原样放进 `attributes`，映射解析不再依赖硬编码字段名：

```python
userinfo = self._userinfo(tokens["access_token"])   # 失败 None，成功 dict
attrs = {**claims, **(userinfo or {})}
return {
    "sub": sub,
    "w3account": attrs.get("w3account") or sub,
    "department": attrs.get("department") or attrs.get("departmentPath") or "",
    "region": attrs.get("region", ""),
    "name": attrs.get("name", ""),
    "attributes": attrs,
    "attributes_available": userinfo is not None,
}
```

`_userinfo()` 现在失败返回 `{}`（`browser_login.py:164`），与「成功但没有 department」不可区分。改成失败返回 `None`；首次建号时 `attributes_available=False` 就跳过映射、用默认角色、写告警审计。

#### 13.3.3 匹配

```python
def match_department(department: str, pattern: str) -> bool:
    if not department:
        return False
    if pattern.endswith("/*"):                       # 预留：将来改成路径形式
        return department.startswith(pattern[:-1])
    return department == pattern                     # 当前：全名精确
```

- 不做子串匹配：`平台部` 不能命中 `平台部/基础设施`。
- 导入映射时 trim 空白；其余按原值比较（大小写敏感）。
- 部门改名会失配，这是「只映射一次 + 扁平名」的固有代价，靠「未匹配部门」清单兜底。

#### 13.3.4 姓名与工号的职责划分（已定）

| 字段 | 用途 | 来源 |
|---|---|---|
| `username` | 登录 ID，全局唯一 | `w3account`（重名时回落 `w3account@oss`） |
| `huawei_w3account` | **真正的工号**，展示与检索用 | `w3account` |
| `display_name` | 展示姓名 | `name`，缺失时回落工号 |

**工号必须从 `huawei_w3account` 取，不能用 `username`**：自动建号在用户名冲突时会写成 `w000001@oss`，手工账号也可能没有工号。`_public_user`（`service.py:32`）已经透传 `huawei_w3account`，后端投影不用改。

显示名同步规则（替换 `service.py:100` 的“一律改成工号”）：

```python
name = identity.get("name") or ""
placeholder = user.get("display_name") in {"", None, user.get("username"), user.get("huawei_w3account")}
if name and placeholder:          # 只补占位值，不覆盖管理员手工改过的名字
    user = self.store.update_user(user["id"], display_name=name)
```

- `name` 为空（userinfo 失败）时不动，避免把姓名清空。
- 存量账号的 `display_name` 目前正好等于工号（上次提交造成的），会命中 `placeholder` 被判为占位值并更新为姓名——迁移是自动的。

### 13.4 写入

`_auto_provision` 增加 `identity` 参数：

1. 建号（沿用现有逻辑：`person`、`w3account`、`display_name = name or w3account`、`home_domain_id=默认域`）。
2. 解析部门映射：
   - 命中 → 授予这些角色，`source='idp'`, `source_ref=<department 原值>`；
   - 未命中或 `attributes_available=False` → 授予默认角色，`source='system'`。
3. 补域成员：把所授角色覆盖到的域补进 `user_domains`（add-only），否则用户进不去对应域（`identity.py:164` 只认成员关系）。
4. 审计 `auth.oidc_provision`，`detail` 记录 `department`、`attributes_available`、命中的映射、授予的角色；未命中时记 `unmatched_department`，供清单聚合。

### 13.5 管理界面

「管理员赋权」页的 SSO 部门映射区块（仅平台管理员可见）：

```
SSO 部门映射                                       [新增映射]
┌──────────────┬────────────┬────────────┬──────┐
│ IdP 部门      │ 授予角色    │ 来源字段    │ 状态 │
├──────────────┼────────────┼────────────┼──────┤
│ 平台部        │ developer  │ department │ 启用 │
│ 安全部        │ auditor    │ department │ 启用 │
└──────────────┴────────────┴────────────┴──────┘

最近 30 天首次登录未命中任何映射的部门： 研发部（3 人）
```

- 新增/编辑映射时，角色下拉只列 `mappable(role) == True` 的业务角色；服务端二次校验。
- 「未匹配部门」清单来自 `auth.oidc_provision` 审计记录，按 `department` 原值聚合，帮助管理员发现新部门、补映射。
- 映射引用的角色纳入 `role_in_use` 判定，禁止删除。

### 13.6 审计与回填

- 每次首次建号写一条审计，包含部门、映射来源、最终角色。
- 可选管理操作「按当前映射回填存量用户」：对 `source` 不属于 `idp` 的既有用户重跑解析，结果以 diff 形式预览后再确认，避免批量误改。

### 13.7 测试

- `tests/test_governance_oss.py`：首次登录 `department=平台部` 命中映射；一个部门多角色取并集；未命中回落默认角色。
- `tests/test_governance_oss.py`：`department` 缺失但 `departmentPath` 存在时仍能解析（兼容回落）。
- `tests/test_governance_oss.py`：`attributes_available=False` 时不映射、不报错、写告警审计。
- `tests/test_governance_oss.py`：已存在用户再次登录不改角色（验证「只首次」语义）。
- `tests/test_admin_roles.py`：映射到管理角色被拒绝（含自定义角色）。
- `frontend/tests/admin.spec.js`：映射区块、未匹配部门清单、业务角色下拉过滤。


---

## 14. P0 实现记录（as-built，2026-11-28）

### 14.1 已落地

| 文件 | 变更 |
|---|---|
| `governance/store.py` | 新表 `role_group_permissions` / `user_service_permissions` / `idp_group_mappings`；`user_roles.source/source_ref` 迁移；组权限/直授/覆盖读取与全量替换方法 |
| `governance/rbac.py` | 新增 `ResourceAccess`：组内权限 ∪ 个人直授 ∪ 全局权限，按资源类型隔离收窄 |
| `identity.py` | `Identity` 新增 `group_permissions` / `service_permissions` / `group_coverage` 与 `can_on_*`；resolver 一次填充 |
| `governance/web.py` | `/me` 暴露三份映射；服务端点改为 `scoped_service(permission=...)`；列表逐项过滤；`/agents` 按 Agent 组过滤 |
| `governance/registry.py` | `service_visible` 与 `ServiceRegistry.visible` 收敛到 `ResourceAccess` |
| `governance/gateway.py` | `call` / `relay` 的可见性与 `tool.execute`/`service.read` 改按资源求值 |
| `conversations.py` | Agent 列表改用 `ResourceAccess(kind="agent")` |

新增测试 `tests/test_permissions_v2.py`（8 例）。全量回归：523 passed / 3 skipped（`file_hub` 一个并发用例在全量运行中偶发超时，单跑通过，与本次改动无关）。

### 14.2 与设计稿的偏差（需评审）

1. **旧 `user_roles.group_id` 授权会自动映射为「组内资源权限」**。旧模型里组级授权只影响可见性、不进权限门（`identity.py` 求值不带 group），导致组级用户「看得见服务却过不了 `service.read`」。P0 把它映射成组内权限，是修复而非等价迁移。
2. **`service_visible` 现在要求 `service.read`**。此前它只看域/组归属，不看权限；现在无任何角色的用户看不到目录。HTTP 端点原本就要求 `service.read`，因此对接口行为无影响（测试里直接调用 `visible()` 的两个用例已按真实授权补齐）。
3. ~~`deny` 仍在求值链里~~ → **已按 v1 决定移除**：`effective_permissions` 只做并集，存量 `effect='deny'` 行不再参与求值。
4. **注册服务只由管理员完成**（v1 决定）：`POST /registry/services` 仍要求全局 `service.write`；组开关不授予注册能力。
5. **组开关只授予使用能力**：服务组 = `service.read` + `tool.execute`，Agent 组 = `agent.read` + `agent.run`；写/管理动作留给管理员级角色，服务端强校验资源类型。
6. **`/me` 已按域聚合组内权限与服务直授**（跨域组算进所有成员域），前端按钮显隐不再低估权限。
7. **只有平台管理员能授予/撤销管理员级角色**：含任一 `*.manage` 的角色（如 `domain_admin`）需要 `platform_admin` 身份；普通 `role.manage` 持有者只能分配业务角色。


### 14.3 v1 范围决定（2026-11-28）

为避免第一版过度设计，明确收敛为：

| 项 | v1 决定 |
|---|---|
| 权限粒度 | **二元**：有权限 / 没有权限。组格不区分读/写/管理 |
| 组开关授予 | 服务组 = `service.read` + `tool.execute`；Agent 组 = `agent.read` + `agent.run` |
| 管理动作 | 注册/修改/删除服务、写权限等只由管理员级角色持有 |
| deny | **不做**，求值只有并集；存量 deny 行不再生效 |
| 注册服务 | 只有管理员（全局 `service.write`） |
| 管理员赋权 | 只有平台管理员能授予/撤销含 `*.manage` 的角色；其余人只能分配业务角色 |
| 赋权页面 | 单独页面「管理员赋权」，仅平台管理员可见；业务角色在「成员授权」页 |
| `/me` 聚合 | 已实现：按域并入组内权限（跨域组算进所有成员域）与服务直授 |
| 域的暴露 | **单域部署下不暴露**：隐藏域选择器、域成员、域列；新建账号自动归属默认域；出现第二个域时自动恢复显示 |

后续若要加「读写分离」，只需在 `SERVICE_GROUP_PERMISSIONS` / `AGENT_GROUP_PERMISSIONS`
上扩展并在 UI 层映射，不需要数据迁移。


### 14.4 P1 实现记录（as-built，2026-11-28）

| 层 | 变更 |
|---|---|
| 后端 | `PATCH/DELETE /api/v1/roles/{id}`；`POST /roles` 支持 `group_ids`；`GET /roles` 增加 `group_ids` / `group_permissions` / `covered_domain_ids` |
| 存储 | `update_role` 全量替换（权限 + 组开关，单事务）；`role_usage` + `delete_role`（内置/被引用拒绝）；`create_role` 支持组 |
| 安全 | 修改/删除含 `*.manage` 的角色需要平台管理员；`PATCH` 支持 `expected` 乐观锁（409） |
| 审计 | `role.update` 记录 before/after，无变化不写；`role.delete` 记录角色快照 |
| 前端 | 新增 `RoleMatrixPage.jsx`（勾选矩阵、单行保存、确认框、创建/删除）与 `AdminGrantPage.jsx`（仅平台管理员） |
| 测试 | `tests/test_admin_roles.py`（4 例）、`frontend/tests/admin.spec.js`（1 例）；前端构建产物已重建 |

已知取舍：

- 矩阵按角色单行保存，一次只能改一个角色（符合原需求）。
- 内置角色整行只读，描述可改。
- 非平台管理员可看到矩阵里的管理员角色行，但保存/删除会被服务端拒绝（返回 403 提示）。


### 14.5 P2 / P3 实现记录（as-built，2026-11-28）

**P2 服务与分组**

| 层 | 变更 |
|---|---|
| 后端 | `GET /groups` 附带 `member_count`（服务 + Agent）；`PATCH /registry/services/{id}` 校验域内组只能挂本域服务，跨域组可共享 |
| 前端 | 新增 `ServiceGroupPage.jsx`：服务/Agent 切换，行=资源、列=所属组（行内即改），侧栏分组 CRUD 与成员数 |
| 测试 | `tests/test_service_groups.py`、`frontend/tests/admin.spec.js` 用例 2 |

**P3 成员授权**

| 层 | 变更 |
|---|---|
| 后端 | `GET /users` 分页/搜索/域与角色过滤，返回 `{items,total,limit,offset}` + `roles`/`domain_ids`/`protected`；`PUT /users/{id}/roles`、`PUT /users/{id}/domains` 幂等集合写入 + `expected` 乐观锁 |
| 存储 | `list_users_page`（批量查角色/域，避免 N+1）、`set_user_roles`、`set_user_domains` |
| 安全 | 不能改自己的角色；管理员级角色仍只由平台管理员操作；平台管理员用户角色受保护 |
| 审计 | `user.roles_set` / `user.domains_set` 记录 before/after，无变化不写 |
| 前端 | 新增 `MemberGrantPage.jsx`：姓名+工号两行、角色 chips、分页、搜索、抽屉编辑（域成员 + 角色 + 有效权限预览）、新建用户 |

已知取舍：

- 域成员以「能进入哪个域」为准；授予域内角色时不会自动补成员关系，界面提示需要手动勾选。
- 有效期（`expires_at`）暂未在 UI 暴露，接口保留扩展位。
- 旧的「服务 / Gateway」标签页里仍有逐条授权区块，属于历史入口，P4/P5 清理。


### 14.6 P4 实现记录（as-built，2026-11-28）

| 层 | 变更 |
|---|---|
| 后端 | `GET /api/v1/service-access`（分页用户 + 每个服务的 `allowed/locked/direct`）；`PUT /users/{id}/service-permissions` 整集合写入 + `expected` |
| 服务层 | `service_access_states` / `set_user_service_access`；继承格抛 `InheritedGrantError` → 409 `inherited_grant` |
| 前端 | 新增 `DirectGrantPage.jsx`：行=用户、列=服务、勾选式矩阵；继承格显示锁并禁用；单行保存 + 确认框 |
| 测试 | `tests/test_admin_direct.py`、`frontend/tests/admin.spec.js` 用例 4 |

已知取舍：

- 直授只保存 `service.read + tool.execute`；服务写/管理仍只属于管理员角色。
- 矩阵一次加载 20 个用户的服务状态（每个用户 3 次查询），用户量大时可加批量聚合接口。
- 直授页同样不能改平台管理员用户。


### 14.7 P5 实现记录（as-built，2026-11-28）

| 层 | 变更 |
|---|---|
| OIDC | `browser_login._userinfo` 失败返回 `None`；`resolve` 输出 `department`（`departmentPath` 兼容回落）、`name`、`region`、`attributes`、`attributes_available` |
| Mock | 演示目录改为真实契约 `department` + `name`，不再返回 `departmentPath` |
| 建号 | `_auto_provision` 按部门精确匹配（支持 `前缀/*`）授予业务角色，`source='idp'` + `source_ref=部门`；未命中/取不到字段回落 `viewer`（`source='system'`）；角色覆盖的域自动补成员关系 |
| 显示名 | 优先 `name`；没有姓名回落工号；只改占位值，不覆盖管理员手工改名 |
| API | `GET/POST/DELETE /api/v1/idp-mappings`，仅平台管理员；拒绝管理员级角色；返回 `mappable_roles` 与 `unmatched_departments` |
| 前端 | 「管理员赋权」页新增 SSO 部门映射区块：映射列表、添加/删除、未匹配部门提示 |
| 审计 | `auth.oidc_provision` 记录部门、映射来源、最终角色、`unmatched_department` |
| 测试 | `tests/test_governance_idp_mapping.py`（5 例）、`test_governance_oss.py`/`test_oss_oidc.py` 更新、admin UI 用例 5 |

已知取舍：

- 只做首次建号映射；换岗/离组不会自动掉权，离职靠停用账号收口。
- 部门是扁平名，没有稳定 ID；部门改名会失配，靠「未匹配部门」清单兜底。
- `name` 缺失时显示名回落工号（不再用部门）。


### 14.8 P6 收尾记录（as-built，2026-11-28）

| 项 | 变更 |
|---|---|
| 旧授权入口 | 删除「服务 / Gateway」里的「设置权限（按权限域 + 群组授权）」整块；`AdminPage` 不再加载 users；授权统一走角色矩阵 / 成员授权 / 直授例外 |
| deny 存量 | 新增 `scripts/cleanup_legacy_grants.py`：默认 dry-run 导出 `effect='deny'` 行，`--apply` 才删除；`ControlStore.legacy_deny_grants` 提供数据 |
| 文档 | `GOVERNANCE_DESIGN.md` §4 与 `ServiceGatewayPermissions.md` 顶部标注「已被取代」，指向本文 |

尚未决定（保持现状）：

- `task.* / resource.* / file.*` 仍按全局权限管理，未引入通用资源分组。
- 授予域内角色时**不自动补域成员**，需要在成员授权抽屉里手动勾选。


### 14.9 单域隐藏（2026-11-28）

按最新决定，域作为“以后有需求再暴露”的能力，当前界面上先收起来：

| 位置 | 单域时 | 多域时 |
|---|---|---|
| 对话顶栏 | 不显示域选择器 | 显示并可选 |
| 成员授权 | 不显示「域成员」与域筛选 | 显示 |
| 服务与分组 | 不显示「域」列与归属域选择 | 显示 |
| 服务注册 | 不显示「权限域」列/选择，自动落默认域 | 显示 |
| 授权列表 / 审计 | 不显示域列 | 显示 |
| 新建账号 | 自动归属并加入默认域 | 保持显式成员管理 |

后端能力全部保留（`domains`、`user_domains`、跨域组、多域 API 均未删除），只是 UI 在 `domains.length == 1` 时收起。创建第二个域后，相关控件会自动出现。

注意：`_bind_default_domain` 只在“单域 + 未指定归属域”时自动补成员；一旦存在多个域就恢复显式管理，避免静默把人加进默认域。


### 14.10 服务多组（2026-11-28）

需求确认：一个服务可能同时属于多个组。落地为多对多：

| 层 | 变更 |
|---|---|
| 数据 | 新增 `service_groups(service_id, group_id)`；`_migrate` 把旧 `services.group_id` 幂等回填；`services.group_id` 保留为「第一个组」的兼容镜像 |
| 存储 | `create_service(group_ids=...)`、`update_service(group_ids=...)`、`add_service_group` / `remove_service_group`、`services_in_group` 走关联表；删除分组会重算镜像列 |
| 求值 | `ResourceAccess` 支持 `group_ids`：任一组的权限命中即通过；旧单值 `group_id` 仍兼容（Agent 仍是单组） |
| API | `POST/PATCH /registry/services` 接受 `group_ids`；`PATCH` 仍兼容 `group_id`（等价于单元素全量替换）；组成员 PUT/DELETE 改为增删单个组 |
| 前端 | 「服务与分组」服务视图改为二维勾选表（行=服务、列=组），勾选为草稿、行内保存 + 确认框后提交；Agent 保持单组下拉（改动同样需确认）；服务详情只展示分组 |

语义：

- 角色只要覆盖其中任意一个组，就能使用该服务（权限取并集）。
- 从一个组移除不影响其他组；删除某个组只移除该组成员关系。
- Agent 仍是单组（`repositories.group_id`），本次不改。


### 14.11 权限矩阵拆分与服务分组列修正（2026-11-28）

- 角色矩阵拆成两个子页：**管理权限**（系统/域/用户/角色/配额/审计）与 **业务权限**（任务/资源/文件 + 服务组/Agent 组）。
- 保存仍是整角色全量：业务页保存时会把管理列的已授权限原样带回，不会互相覆盖。
- 新建/删除角色只放在「管理权限」页；业务页只负责编辑业务列。
- 「服务与分组」的分组列不再依赖“当前是否有服务”：即使还没有注册服务，已创建的分组也会作为列显示；域不匹配的单元格置灰禁用，而不是把整列藏起来。
