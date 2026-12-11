# MCP 域命名空间权限方案

状态：2026-12-08 已批准，§10 全部采用建议项；P0–P4 已在 develop 分支实施（实施中的调整见 §11）。本文提出把所有 MCP（第一方与第三方）的数据访问统一到“治理域 → MCP 命名空间”的模型上，并给出平台对 MCP 的通用接口契约、各第一方包的落地方式、迁移与分期。

## 0. 目标与非目标

目标

1. **每个 MCP 的数据按治理域分区**：同一个域在一个 MCP 上对应一个命名空间（namespace），域内主体可访问。
2. **访问规则只有一处来源**：用户能访问某个域，就能访问该域在各 MCP 上的命名空间；Agent 能访问其所属域的命名空间。
3. **一个 MCP 跨域服务**：知识库、文件中转站这类共享 MCP 由一个进程同时服务多个域，每次调用都由平台告诉 MCP “调用者能看哪些命名空间、有什么权限”，MCP 在内部按命名空间隔离数据。
4. **第三方 MCP 可用同一套接口**：获取命名空间清单、接收命名空间变化、校验调用者视图，并正确管理自己的分区；不需要访问平台数据库或共享平台内部密钥。

非目标

- 不改变现有“安装 ≠ 发布 ≠ 授权”原则：MCP 能否挂给某个 Agent，仍由现有绑定 / 包启用状态决定；本方案只决定“挂上之后能看哪些数据”。
- 不替代 MCP 内部更细的业务规则（如知识投稿需审批、文件 revision 前置条件）。
- 不提供多租户执行隔离（目录 / venv 隔离仍不是安全沙箱）。

## 1. 现状（以当前代码为准）

| MCP | Agent 侧范围 | 人工（网页）侧范围 | 问题 |
|---|---|---|---|
| 文件中转站 `first_party/file_hub` | `service_resolver._attach_file_hub` 签发的 agent grant 只含 actor / run / turn，**不含空间范围**；提示词明确写“所有空间共享，本期无 Agent 隔离” | `file_hub/backend/web.py` 把用户在**所有成员域**的权限并集后判断 `file.read/write/delete`，空间全局可见 | 任一 Agent、任一域成员都能读写所有空间 |
| 知识库 `first_party/knowledge` | 按 actor 字符串（`admin` / `default` / `repo:<id>`）存 binding，列出可读 / 可投稿的“项目”（代码里叫 namespaces）；grant 复查 binding revision 与运行存活 | `knowledge/backend/web.py` 的 `reader` 允许**任何登录成员读全部项目**；写操作要求工作区管理员 | 项目与治理域无关；Default Agent 首次使用即绑定最多 40 个启用项目（全局） |
| 信息台 `first_party/info_board` | `mcp_runtime.issue_grant` 只含 `{actor, kind, exp}`，只用于署名 | 登录成员读全部 | 文档已注明“无 per-agent 可见性边界” |
| 第三方包（如 `examples/mcp-packages/echo_panel`） | 同上，只有署名 grant | iframe 能力票据，不含域 | 平台没有任何接口告诉第三方 MCP 调用者属于哪个域 |

治理侧已有的基础：`domains` 表、`user_domains` 成员关系、`Identity.domains / current_domain`、仓库安装的 `domain_id`（NULL 视为默认域）、会话的 `domain_id`、`ResourceAccess`（组内权限 ∪ 直授 ∪ 按域收窄的全局权限）。本方案在这些之上建立命名空间，不另起一套身份体系。

## 2. 核心模型

### 2.1 术语

- **域（domain）**：治理域，`governance.domains`。
- **命名空间（namespace）**：某个 MCP 包在某个域上的数据分区，标识为 `(package_id, namespace_id)`。`namespace_id` **直接使用 `domain_id`**（稳定、不随域改名变化）；展示用域的 `code` / `name`。
- **平台公共命名空间 `platform`**（可选，见决策点 2）：所有登录成员可读、平台管理员可写，用于信息台公告、存量全局数据过渡。
- **包内对象**：知识库项目、文件空间、信息台帖子等。**每个对象恰好属于一个命名空间**。授权只在命名空间粒度计算；MCP 自己的对象级规则在命名空间之内继续生效。

> 命名冲突提示：知识库代码里的 `namespaces` 表实际是“项目”。本方案中“命名空间”专指域分区，知识库内部的概念在 UI 和文档中统一称“项目”，代码改名放到迁移阶段一并处理。

### 2.2 权限集合

每个命名空间上的权限只有三级，MCP 可再映射到自己的工具：

| 权限 | 含义 |
|---|---|
| `read` | 列出、搜索、读取该命名空间的对象 |
| `write` | 创建、修改、投稿、上传 |
| `manage` | 删除、配额、审批、命名空间级设置 |

### 2.3 视图（NamespaceView）

平台针对“主体 × 包”计算出一个视图：

```json
{"home": "<domain_id>", "namespaces": {"<domain_id>": ["read", "write"], "platform": ["read"]}, "revision": 42}
```

- `home`：工具调用省略 `namespace` 参数时的默认命名空间。
- `revision`：注册表与授权状态的版本号，MCP 可据此判断缓存是否过期。
- 视图**只由平台计算**，MCP 不自行推导域成员关系。

## 3. 视图计算规则

| 主体 | 视图 | 说明 |
|---|---|---|
| 人（网页 / 包页面） | 每个**有效成员域** D：`read`；若在 D 有 `<pkg>.write` → 加 `write`；有 `<pkg>.manage` → 加 `manage`。平台管理员：全部命名空间 `manage`。另加 `platform: read` | 对应“能访问域就能访问该域命名空间”。页面默认定位到当前域（沿用 `X-Domain-Id` 选择器），可在用户的多个域之间切换 |
| 仓库 Agent（安装 I） | `{domain(I): 绑定授予的权限}` + `platform: read` | `domain(I)` = 安装的 `domain_id`，NULL 视为默认域。读写级别来自现有绑定（知识 binding 的读 / 投稿、文件中转站读 / 写）。**不包含**其他域，除非有显式跨域共享（§8 P5） |
| Default Agent 轮次（会话所有者 U，会话域 C） | U 的人工视图 ∩ `{C, platform}` | 代表用户行事，权限不超过用户本人在会话域的权限，也不扩展到用户的其他域。每轮计算，用户被移出域后下一轮立即失效 |
| Admin Agent | 全部命名空间 `manage`，`on_behalf_of` 记录发起的平台管理员 | 写操作要求工具调用显式给出 `namespace`（不使用 home 默认值），防止误写默认域 |
| 看护 Agent / 服务账号 | 空 | 与现有约束一致 |

所有主体均需满足包已启用、绑定有效等现有前置条件；视图只在其上收窄，不放宽。

## 4. 平台 ↔ MCP 接口契约（第一方、第三方通用）

### 4.1 清单声明（`mcp.yaml` 新增 `namespaces` 段）

```yaml
namespaces:
  mode: per-domain          # none（默认，保持现有全局行为）| per-domain
  platform_namespace: true  # 是否需要平台公共命名空间
  tool_rights:              # 工具 → 所需最低权限；平台据此过滤对主体可见的工具
    knowledge_catalog: read
    knowledge_search: read
    knowledge_read: read
    knowledge_submit: write
  sync:                     # 可选：平台主动推送命名空间期望状态
    path: /namespaces/sync
```

强制开关不在清单里，由运营方在平台配置中决定（见 §11）：`[namespaces] enforce = ["knowledge", ...]` 或 `"all"`。

- `mode: none` 的包保持现状（全局、署名 grant），第三方包按需迁移。
- `tool_rights` 让平台在挂载时，对视图中最高权限不足的主体隐藏写工具（与 `deployment_gateway` 过滤工具的方式一致）；MCP 仍必须逐次校验，平台过滤不是唯一防线。

### 4.2 命名空间注册表（MCP 拉取）

```
GET /api/mcp/v1/packages/{package_id}/namespaces
Authorization: Bearer <包控制凭据>
If-None-Match: "<revision>"
→ 200 {"revision": 42, "namespaces": [
     {"id": "<domain_id>", "code": "finance", "name": "财务域", "state": "active"},
     {"id": "platform", "code": "platform", "name": "平台公共", "state": "active"}]}
```

- `state`：`active` / `readonly`（域停用）/ `archived`（域删除，数据保留、不再签发新视图）。
- MCP 在启动时、收到推送提示时、发现 grant 中 `revision` 比本地新时拉取。注册表是**唯一事实来源**，MCP 本地只存镜像。

### 4.3 期望状态推送（平台推给 MCP，可选）

```
POST {sync.path}
Authorization: Bearer <平台→包控制凭据>
{"revision": 43, "namespaces": [...完整列表...]}
→ 200 {"applied_revision": 43}
```

- 推送的是**完整期望集合**，不是增量事件，MCP 幂等应用（创建分区、标记只读 / 归档）。
- 平台按包记录同步状态，失败指数退避重试；共享服务页显示“命名空间同步滞后”。
- 未声明 `sync` 的包只靠拉取，平台不阻塞域的创建。

### 4.4 调用者视图凭据（grant v2）

平台挂载 MCP 时签发：

```json
{
  "v": 2, "iss": "agent-base", "aud": "<package_id>", "jti": "...", "exp": 1765000000,
  "sub": {"kind": "agent", "id": "repo:finance-agent", "installation_id": "..."},
  "on_behalf_of": "<user_id 或 null>",
  "view": {"home": "<domain_id>", "namespaces": {"<domain_id>": ["read", "write"]}, "revision": 42},
  "run_id": "...", "turn_id": "..."
}
```

- **签名**：推荐 Ed25519，平台在 `GET /api/mcp/v1/keys` 公布公钥，第三方只能验签，无法伪造；过渡期仍可沿用现有每包 HMAC 控制密钥（决策点 6）。
- **有效期**：不超过所属 Run / 轮次的截止时间。
- **存活校验**：`POST /api/mcp/v1/grants/introspect`（包控制凭据）→ `{"active": true, "view": {...}, "reason": null}`。**写操作必须做存活校验**（可缓存 ≤10 秒），读操作可只验签和 `exp`。这取代知识库 / 文件中转站直接读平台 SQLite 判断 run/turn 存活的做法，第三方因此无需访问平台数据库。
- 网页侧：平台自身的 HTTP 路由直接用同一个视图函数；iframe 包的能力票据携带相同的 `view` 声明。

可选字段 `view.permissions`：`{"<domain_id>": ["<本包自定义权限>"]}`。仅当包声明了 `permissions.custom`、调用者是人类主体（`sub.kind=user`）且持有该权限时下发；Agent 主体（包括代表人类的 `on_behalf_of`）不下发；旧版 MCP 忽略未知字段即可。详见 [MCP 自定义权限](McpCustomPermissions.md)。

### 4.5 MCP 端义务（写入包开发规范与模板）

1. 每个对象持久化 `namespace_id`；跨命名空间的移动 / 复制要求两侧都有 `write`。
2. 每个工具接受可选参数 `namespace`（id 或 code），缺省取 `view.home`；Admin Agent 的写操作不得缺省。
3. 列表 / 搜索只返回视图内命名空间的数据。
4. 错误语义：视图外的命名空间或对象 → **404 `namespace_not_found`**（不暴露是否存在）；视图内但权限不足 → **403 `namespace_forbidden`**。
5. 工具参数中的 `namespace` 永远不可信，必须与 `view` 比对。
6. 审计记录 `namespace_id`、`sub`、`on_behalf_of`，不记录正文和凭据。
7. 命名空间 `readonly` 时拒绝写，`archived` 时拒绝一切新访问但保留数据。

### 4.6 SDK 与模板

- `first_party/_shared/python/namespaces.py`：验签、`require(view, namespace, right)`、注册表客户端（带 ETag）、同步端点处理器、introspect 客户端（带短缓存）。
- 更新 `first_party/_template` 与 `examples/mcp-packages/echo_panel`，作为第三方接入示例；`docs/MCP_PACKAGE.md` 增加 §namespaces。

## 5. 各第一方 MCP 落地

### 5.1 文件中转站

- `spaces` 增加 `namespace_id`；空间 slug 唯一性从全局改为 `(namespace_id, slug)`。
- 每个命名空间自动创建一个默认空间；配额默认取 `domains.storage_quota_mb`（已存在字段，当前未使用），0 表示沿用包默认配额。
- MCP 工具 `file_spaces` 等只返回视图内空间；去掉提示词中的“无 Agent 隔离”。
- 网页 API：按命名空间逐个判断 `file.read/write/delete`（在该域的有效权限），不再跨域并集。
- 上传 / 下载数据面授权（upload / file grant）继承签发时的命名空间，并在使用时复查。

### 5.2 知识库

- 项目表增加 `namespace_id`（所属域）。
- binding 继续按 actor 存储，但读 / 投稿的项目必须落在该 actor 的视图内：绑定时校验，签发 grant 时再与视图求交。
- Default Agent 不再持有全局 40 个项目的绑定，改为每轮按“会话域内、用户可读的项目”计算。
- 网页：`reader` 改为按视图过滤；写 / 审批从“工作区管理员”改为在该域具有 `knowledge.write` / `knowledge.manage`（平台管理员不变）。
- 共享部署路径（`migration.builtin_grant`）同样签发 v2 视图。

### 5.3 信息台

- `posts` 增加 `namespace_id`。Agent 发帖写入 home 命名空间；阅读范围为视图内命名空间加 `platform`。
- 平台管理员可发到 `platform`（全员公告）。

### 5.4 第三方包

- 默认 `mode: none`，行为不变。
- 声明 `per-domain` 后，平台开始提供 §4 的接口，并签发 v2 grant；`enforce` 前先跑 `shadow`。

## 6. 平台内部改动

- 新模块 `src/agent_base/namespaces.py`：
  - 注册表表 `mcp_namespaces(package_id, namespace_id, domain_id, state, revision, synced_revision, sync_error)`；
  - `view_for(principal, package)` 唯一视图计算入口；
  - v2 grant 签发 / 验签、introspect、密钥管理。
- 治理：域的创建 / 改名 / 停用 / 删除触发 `reconcile()`，推进 `revision` 并调度推送。
- 挂载入口统一传入主体上下文（actor、安装域、会话域、会话所有者），涉及：`conversations.execute`、`service.py` 的 Run 执行、`service_resolver._attach_file_hub`、`knowledge/backend/service.attach`、`mcp_runtime.attach_packages`。
- `mcp_web` 的能力票据与包页面路由携带视图。
- 前端：包页面展示“所属域”标签和域切换（复用现有域选择器）。

## 7. 迁移与兼容

1. **只打标签，不搬数据**：存量对象加 `namespace_id`，数据位置不变。
2. **影子模式（shadow）**：每个包先以 shadow 运行（配置 `[namespaces] enforce` 未列出即 shadow）。视图照常计算、照常签发，MCP 记录“若强制将被拒绝”的审计事件但不拒绝。评审审计后切 `enforce`。
3. **存量归属**（决策点 3）：给出与 `scripts/migrate_permission_legacy.py` 同风格的迁移脚本，默认只出报告，`--apply` 前做 SQLite 备份；归属映射可由管理员逐项调整。
4. **兼容**：`mode: none` 的包继续接受 v1 grant；包切到 `enforce` 后拒绝 v1。
5. **回滚**：把包切回 `shadow` 即恢复旧行为，命名空间标签保留无害。

## 8. 分期

| 阶段 | 内容 | 验收 |
|---|---|---|
| P0 平台基础 | 注册表、域生命周期联动、视图计算、grant v2、introspect、公钥、`mcp.yaml` 解析、SDK | 视图规则逐行单测（§3 表格每格一条）；域改名不改 id；域停用变 readonly |
| P1 文件中转站 | 空间归属、工具 / 网页按视图、数据面 grant 继承 | 两个域的 Agent 和成员互相不可见；跨域 404；只读成员写入 403；影子审计正确 |
| P2 知识库 | 项目归属、binding 校验、Default Agent 按轮计算、网页按视图 | 现有知识测试全绿；Default Agent 只见会话域项目 |
| P3 信息台 | 帖子归属、platform 公告 | 域帖仅域内可见，平台公告全员可见 |
| P4 第三方 | 模板与 echo_panel 接入、文档 | 示例包只用公开接口即可完成拉取、推送、验签、introspect |
| P5 跨域共享（可选） | 显式命名空间共享：域 A 的命名空间以 read/write 共享给域 B 或某个 Agent 安装；预期集合写入、审计 | 撤销共享后下一次调用立即失效 |

每阶段都过 `scripts/ci.py full`（含浏览器与真实进程用例）。

## 9. 安全要点

- 视图只在平台计算，MCP 不读平台数据库、不持有平台私钥。
- 用 `domain_id` 而非 `code` 标识命名空间；删除后重建同名域得到新 id，不继承旧数据。
- Default Agent 视图 ⊆ 用户本人视图，防止通过 Agent 越权（confused deputy）。
- 写操作必须存活校验，撤销成员关系、取消 Run、结束轮次后写入立即失败。
- 404 / 403 语义区分，防止枚举其他域的命名空间。

## 10. 待决策问题

| # | 问题 | 选项 | 建议 |
|---|---|---|---|
| 1 | 域成员是否默认拥有读权限 | A 成员即可读（你的原始设计）；B 还需要该域的 `<pkg>.read` | **A**，写和管理靠域内角色权限 |
| 2 | 是否引入平台公共命名空间 `platform` | 要 / 不要 | **要**：信息台公告和存量全局数据需要落脚点 |
| 3 | 存量数据归属 | 全归默认域 / 全归 platform / 按包分别处理 | **按包**：文件和知识归默认域（收紧）；信息台帖子归 platform（保持现有全员可见） |
| 4 | Default Agent 视图范围 | 仅会话域 / 用户所有成员域 | **仅会话域**，与会话的域归属一致 |
| 5 | 跨域共享机制 | 命名空间共享表 / 复用治理分组（groups） | **共享表**：语义直接，不和服务分组的收窄规则混在一起 |
| 6 | grant 签名 | 沿用每包 HMAC / 改 Ed25519 公钥 | **Ed25519**，第三方只能验签 |
| 7 | 域停用后的命名空间 | 只读 / 不可见 | **只读**，便于导出和审计 |
| 8 | Admin Agent 写操作 | 允许默认 home / 必须显式指定命名空间 | **必须显式** |

## 11. 实施记录与调整（2026-12-08）

| 项 | 实施 |
|---|---|
| 强制开关 | 从清单字段改为运营配置 `[namespaces] enforce`（包 id 列表或 `"all"`），默认全部 shadow。理由：是否强制是部署方的迁移决定，不应由包作者写死；回滚只改配置不改包。 |
| 平台模块 | `src/agent_base/namespaces.py`：注册表、视图（§3）、Ed25519 签名与公钥、introspect、推送、`/api/mcp/v1/*` 路由、`principal_for_actor`（把 `admin` / `default` / `repo:` / `agent:` 与对话轮次映射到主体）。 |
| 包 SDK | `first_party/_shared/python/namespaces.py`，自包含，不依赖 `agent_base`。 |
| 文件中转站 | 空间 `namespace_id`；存量空间归默认域，每个活跃域自动一个空间（slug = 域 code）。Agent 授权仍是包内不透明 grant，视图写入 grant 定义；人类 API 在空间所属域逐项检查权限。 |
| 知识库 | 项目表新增列名为 `domain_id`（表本身叫 `namespaces`，避免同名混淆），值即平台命名空间 id。所有签发路径（兼容路径与共享内置部署）都与视图求交；enforce 下 Default Agent 每轮取会话域内可读项目。 |
| 新治理权限 | `knowledge.write`、`knowledge.admin`（授予 `domain_admin` 与 `platform_admin`），对已有数据库由附加式升级补齐，不覆盖管理员对既有权限的调整。工作区管理员保留全部知识库写权限。 |
| 信息台 | 首个使用公开 v2 授权的第一方包；存量帖子归 `platform`；enforce 下写操作实时 introspect，拒绝 v1 授权。 |
| 第三方 | `examples/mcp-packages/echo_panel` 只用 SDK、公钥和推送即可按域隔离便签（端到端测试 `tests/test_namespaces.py`）。 |
| 文件中转站（续，2026-12-08） | 空间概念对用户隐藏：一个域一块文件区，用文件夹组织；手动建的多余空间并入所属域的同名文件夹（`space.merge` 审计），不再允许新建。新增 `file_domains`/`file_mkdir`/`file_copy`，`file_list` 返回子文件夹；跨域复制只增元数据、共享 blob（写时分开），需来源 read + 目标 write。Agent 用 `fh` 命令行经数据面 `/data/agent/*` 流式传文件（同一 grant 与视图校验），不再经 MCP base64。仓库 Agent 可由平台管理员改域（`PUT /api/repos/{repo_id}/domain`）。 |
| 未做 | P5 跨域共享（可选）。§7.3 的独立迁移脚本未单独提供：归属打标在各包启动 / 签发时自动执行并写审计，结果可在审计中逐条核对。 |

