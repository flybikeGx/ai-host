# 服务 / Gateway 注册与权限分域（AIHO-26）

> **已被取代（2026-11-28）**：服务分组的权限模型以
> [`PermissionModelRedesign.md`](PermissionModelRedesign.md) 为准。本文的「权限域 + 群组收窄 +
> 用户/角色逐条授权」已由「服务组开关 + 角色矩阵 + 成员授权」取代；服务注册仍仅管理员可操作。


> 状态：已实现（方案 B，跨域群组）；为方案 A（服务原生多权限域）预留扩展。
> 更新日期：2026-11-22

## 已确认（floatingtony，2026-11-22）

- 「gateway」= 治理面服务目录里的 **MCP server 等服务**（`services` 表），不是 `deployment_gateway` 部署实例。
- 管理员要能注册不同的服务，并为每个服务设置所属的**权限域**、群组与访问授权。
- **当前实现方案 B（跨域群组）**；设计上为未来**方案 A（服务原生多权限域）**预留扩展空间，不做会堵死 A 的建模。

## 目标

在 `/admin` 补「服务 / Gateway 注册」区块：管理员注册一个服务（MCP server 等）加入 gateway，设置它所属的权限域与群组，按分域给用户/角色授权，提供完整界面。

## 现状核对（后端已基本就绪，本任务主要是界面 + 流程打通 + 跨域群组联调）

- `services` 表（control.sqlite）已有 `domain_id / group_id / name / transport(remote|embedded) / endpoint / credential_ref / status / description`。
- 注册中心接口已有：`POST /api/v1/registry/services`（即「加入 gateway」的 `ServiceRegistry.register`）、`GET/PATCH/DELETE /registry/services/{id}`、`PUT /tools`、`POST /check`、`GET /server-json`；分别走 `service.read` / `service.write` / `service.manage` 权限。
- 网关调用与反代已有：`POST /api/v1/gateway/call`、`/api/v1/gateway/services/{id}/mcp`。
- AIHO-25 补充：`groups.domain_id` 可空（跨域群组）、群组 CRUD 与成员管理、`/admin` 页面（用户与角色 / 资源群组 / 审计三区块）。

## 权限域模型（方案 B，锁定）

- 一个服务归属一个**归属域**：`services.domain_id`，注册时必选；默认在该域内可见 / 可被调用。
- 跨域共享通过**跨域群组**（`groups.domain_id = NULL`，AIHO-25 已支持）：把服务加入跨域群组后，被授予该群组的用户（可来自多个域）即可见；跨域群组仅 `platform_admin` 可建 / 赋（D4）。
- 按域差异化授权：授权记录本身带「域 + 组」（`user_roles.domain_id + group_id`），因此“财务域只读、销售域可写”这类按域差异也能表达。

## 设计约束（为未来方案 A 预留）

方案 A = 服务原生属于多个权限域（`services` ↔ `domains` 多对多）。本任务按 B 实现，但遵循以下约束，使后续切 A 是**加性扩展**而非重写：

1. **集中可见性解析**：新增/收敛一个解析函数（类似 AIHO-25 的 `targets()`，例如 `visible_services(identity)` / `service_domains(service_id)`）；服务列表、`gateway.call`、`gateway.relay`、健康检查与审计**只经它**判断“谁可见 / 属于哪些域”，调用点不直接写 `WHERE domain_id=?`。未来切多域只改这一处。
2. **`services.domain_id` 语义固定为「归属域」**：只用于归属 / 审计 / 默认回退；可见性一律走解析层，不把“单域”假设散落到路由。
3. **接口契约保持加性**：当前 `POST /api/v1/registry/services` 的 `domain_id` 保持单值；未来 A 通过新增 `service_domains` 关联表与 `POST/DELETE /api/v1/registry/services/{id}/domains` 之类接口扩展，不破坏现有契约。
4. **群组模型**：现已改为 `service_groups` 多对多（见 `PermissionModelRedesign.md` §14.10），单个服务可属多组；跨域群组仍用于多域共享。
5. **迁移不堵死**：不在本任务引入“单域专属”的冗余列或唯一约束；命名与索引规划为未来 `service_domains(service_id, domain_id)` 留位（不必现在建空表）。

## 缺口

1. `/admin` 目前只有「资源群组」的成员管理（把已有服务/Agent 归组），**没有注册新服务的界面**——管理员无法在界面上「加入一个服务到 gateway」。
2. 「按权限域设置权限」缺一站式流程：注册服务时选权限域 → 选群组 → 对用户/角色按「域 + 群组」授权，目前散落在多个接口，无界面串联。
3. 跨域群组与服务归属的校验要打通：`create_service` / `update_service` 现在要求 `group.domain_id == service.domain_id`；需允许服务加入跨域群组，并遵守 D4（跨域群组仅 `platform_admin` 可建 / 赋）。

## 工作项

1. **后端**（优先复用，不重复造表）
   - 按「设计约束 1」收敛服务可见性 / 域解析到单一解析层；`registry.list`、`gateway.call`、`gateway.relay` 等改走解析层。
   - 打通跨域群组校验：允许服务加入跨域群组（`group.domain_id IS NULL`），并守 D4；域内群组仍校验 `group.domain_id == service.domain_id`。
   - 若需要「注册 + 授权一步完成」，由前端在注册后串联 `/grants/roles` / `/grants/permissions`，不新增不必要接口。
   - 补齐 `domain_admin` 在服务/群组列表上的域级过滤（AIHO-25 已标注的既有缺口），至少服务注册列表按可域过滤。

2. **`/admin` 前端新增「服务 / Gateway」区块**
   - 列表：现有 gateway 服务（权限域、group、transport、endpoint、status、最近健康检查）。
   - 新增服务表单：name、权限域（domain，必填）、group（可选，本域或跨域）、transport（remote/embedded）、endpoint、credential_ref（仅环境变量名）、description。
   - 编辑 / 删除 / 健康检查（`POST /check`）/ server.json 查看。
   - 「设置权限」：按权限域对用户/角色授权（`domain_id + group_id + role/permission`），复用既有 grants 接口。

3. **权限与审计**
   - 写操作按钮按权限显隐（`service.write` / `service.manage`；auditor 只读）；后端强校验，非管理员 403。
   - 复用既有 `service.register / update / remove / check` 审计动作；新增授权动作走既有 grant 审计。

4. **测试**
   - 后端：服务注册带跨域群组、分域授权、`domain_admin` 域级过滤、非管理员 403；可见性解析层单独覆盖（为未来切 A 时回归方便）。
   - 前端：新增/编辑/删除服务、健康检查、按权限显隐。
   - `python3 scripts/ci.py full` 必须 exit 0。

## 依赖与顺序

- 依赖 **AIHO-25** 确认（其 `/admin` 骨架与群组模型是本任务地基）。
- 不在本任务范围：`deployment_gateway` 部署实例的权限模型；方案 A（服务原生多权限域）本体——仅按上文“设计约束”预留，不实现。

## 验收

- 管理员可在 `/admin` 界面完成：注册一个服务（MCP server 等）到 gateway → 设置其权限域与群组 → 按权限域给用户/角色授权，全程可审计；非管理员界面入口不可见且后端 403。
- 服务按「权限域 + 群组」正确收窄可见性（与 AIHO-25 的可见性收窄一致）。
- 可见性判断集中在解析层，调用点不散落单域假设；未来加 `service_domains` 关联表即可切到方案 A，无需改网关路由与审计。
- 测试全绿，附命令与报告。
