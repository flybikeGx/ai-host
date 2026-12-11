# MCP 自定义权限

状态：2026-12-10 设计，2026-12-11 实施（第一阶段：mcp.yaml 包）。基于 [MCP 域命名空间权限方案](McpNamespaceDesign.md) 的 grant v2 视图扩展。

## 1. 目标

- MCP 包可以声明自己的权限，例如知识库的“知识审批”、某业务 MCP 的“报销审批”。
- 平台把这些权限登记进治理权限目录，管理员在「权限治理 → 权限矩阵」中把它们授予角色，再按域分给用户，和内置权限的操作完全一样。
- MCP 通过平台签发的调用者视图（grant v2 / introspect）得知调用者在各命名空间持有哪些自定义权限，自行决定是否放行。平台在前端隐藏入口和过滤工具都不能替代 MCP 自己的校验。

## 2. 向后兼容（硬性规则）

- **没有声明就是没有**：`permissions.custom` 缺失或为空数组时，包没有自定义权限。平台不推断、不补默认值，视图中也不出现 `permissions` 字段。
- 已有字段 `permissions.api`、`namespaces.tool_rights`、`namespaces.permission_rights` 的语义不变。
- grant v2 的 `v` 保持 2；`view.permissions` 是新增的可选字段。旧版 MCP 会忽略未知字段，因此不受影响。
- 包卸载或停用时，不删除权限目录中的记录，也不删除角色授予关系，以免重装后授权丢失。矩阵中把这类权限标为“已卸载”，平台也不再把它们写入视图。

## 3. 清单声明（`mcp.yaml`）

```yaml
permissions:
  anonymous: false
  session: same-origin-cookie
  api: [knowledge.write, knowledge.admin]
  custom:                         # 可选；缺省 = 无自定义权限
    - name: knowledge.admin       # 必填，全局唯一的权限名
      label: 知识审批              # 必填，矩阵列名，≤ 12 个字
      description: 审批投稿、管理知识项目（在项目所属域内生效）
      grants: manage              # 可选：read | write | manage，持有本权限时在该域命名空间获得的权利
```

校验规则（`mcp_packages.py`，校验失败时拒绝加载这个包）：

| 字段 | 规则 |
| --- | --- |
| `name` | 匹配 `^[a-z][a-z0-9_-]*\.[a-z][a-z0-9_.-]*$`，不能重复。第三方包的前缀必须等于包 id（其中 `-` 换成 `_` 后也接受），不能与内置平台权限重名。第一方包可以认领 `BUILTIN_PERMISSIONS` 中以自己 id 为前缀的权限（如 `knowledge.*`）。 |
| `label` | 非空字符串，最长 12 个字符 |
| `description` | 可选字符串，最长 200 个字符 |
| `grants` | 可选，取值 `read`、`write`、`manage`；相当于把本权限追加进 `namespaces.permission_rights[grants]` |

`permissions.api` 和 `frontend.requires` 可以引用本包 `custom` 中声明的权限名。

## 4. 治理登记

- `permissions` 表新增 `label TEXT NOT NULL DEFAULT ''`、`source TEXT NOT NULL DEFAULT 'builtin'` 两列，迁移时用 `ALTER TABLE ... ADD COLUMN` 补齐。内置权限的 `source` 为 `builtin`，包权限为 `package:<package_id>`。
- 服务启动时以及每次读取 `GET /api/v1/permissions` 时，平台遍历已安装的包并调用 `GovernanceStore.register_package_permissions(package_id, custom)`，幂等地 upsert `label`、`description` 和 `source`。
  - 权限名已被另一个包登记：拒绝并报错。
  - 权限名已作为 `builtin` 存在：只更新 `label` 和 `description`，`source` 保持 `builtin`，保证内置角色的默认授予不变。
- 新登记的包权限**不会自动授予任何角色**，平台管理员角色例外：它始终拥有全部权限。
- `GET /api/v1/permissions` 的每条记录新增 `label`、`source`、`description`、`package_id`、`package_title`（声明该权限的包，未声明为 null）、`installed`（声明它的包当前是否已安装）字段，旧字段保持不变。

## 5. 权限矩阵

- 列按来源分组：“平台管理”和“任务/资源/文件”两组不变，每个包单独一组，组名为包标题（如“知识库”）。
- 列名使用 `label`，悬停时显示 `name：description`。未安装的包权限加“（已卸载）”后缀，仍然可以取消勾选。
- 角色授予和按域分配沿用现有流程，不新增接口。

## 6. 下发给 MCP

`namespaces.view_for` 计算人类主体的视图时，对每个域同时计算该用户在这个域持有的、属于本包 `custom` 的权限：

```json
"view": {
  "home": "<domain_id>",
  "namespaces": {"<domain_id>": ["read", "write"]},
  "permissions": {"<domain_id>": ["knowledge.admin"]},
  "revision": 42
}
```

- 只有包声明了 `custom`，并且用户确实持有其中至少一项时，才写入 `permissions`。
- 平台管理员在每个域都持有本包声明的全部自定义权限。
- 已停用的域只保留 `read`，`permissions` 中不列出该域（与决策 7 一致）。
- 只有人类主体（`kind=user`）的视图包含 `permissions`。所有 Agent 主体（Admin / Default / 仓库 Agent，包括代表人类的 `on_behalf_of`）第一期都**不**下发自定义权限：审批类权限的设计意图就是只给人。
- `POST /api/mcp/v1/grants/introspect` 返回同样的视图。
- `namespaces.tool_rights` 的值除了 `read`、`write`、`manage`，也可以是本包声明的自定义权限名。平台当前只校验 `tool_rights`，不据此隐藏工具；MCP 必须在每次调用时自己校验。

## 7. 范围

- 第一期：`mcp.yaml` 包，包括第一方和第三方（`examples/mcp-packages`）。知识库改为在自己的 `mcp.yaml` 中声明 `knowledge.write` 和 `knowledge.admin`。
- Agent Repo 的 `Installation.md` / `agent.yaml` 中的 `mcp.servers` 是 Agent 私有的常驻进程，不经过 grant v2，**不支持自定义权限**。需要让“人”审批或授权的能力，应发布为 MCP 包（见 [MCP_PACKAGE.md](MCP_PACKAGE.md)），再由 Agent 绑定使用。`export-guild.md` 会写明这一点。
- schema_version:3 共享服务部署接入自定义权限，留待第二期。

## 8. 验收

1. 不含 `permissions.custom` 的包（echo_panel 改造前）安装、调用、视图与改造前完全一致，`view` 中没有 `permissions` 键。
2. 声明了 `custom` 的示例包安装后，权限矩阵出现该包分组。勾选后为用户分配角色，下一次签发的 grant 的 `view.permissions` 中包含该权限；取消后不再包含。
3. 第三方包声明别的前缀、内置平台权限名或重复名时，加载失败，错误信息指出具体字段。
4. 卸载后矩阵显示“（已卸载）”，原有授予关系保留；重装后恢复生效。
5. 知识库的审批行为不变，矩阵显示“知识写入 / 知识审批”。
