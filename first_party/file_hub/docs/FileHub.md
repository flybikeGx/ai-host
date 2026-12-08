# FileHub 文件中转站

FileHub 是基座内置的共享文件存储服务：一个常驻进程同时提供 **Streamable HTTP MCP 控制面** 和 **HTTP 数据面**，供 dsh 执行入口在 Run、对话轮次和 Admin 工作之间交换持久文件，并为人类管理页/自动化提供 `/api/files/*` 管理 API。

文件**按治理域存放、用文件夹组织**：每个域恰好一块文件区（内部仍叫 space，slug = 域 code），人和 Agent 只能访问自己视图内的域（规则见 [MCP 域命名空间方案](../../../docs/McpNamespaceDesign.md) §3）。有权限时可以把文件或整个文件夹**跨域复制**：复制只新增元数据、共享同一份内容，任一方修改时才分开（copy on write）。人类入口是侧栏「文件」里的 `/files` 页面（域切换、文件夹浏览、上传文件/文件夹与断点续传、下载与预览、移动/复制/删除、域配额，以及「可访问此域的 Agent」与仓库 Agent 改域）；`/dashboard` 的「核心共享服务」只展示状态和用量。

> 域隔离由 `[namespaces] enforce = ["file-hub"]`（或 `"all"`）开启；未开启时为影子模式，越域访问只写 `namespace.shadow_deny` 审计、不拦截。页面会显示当前模式。

## 1. 启停与配置

```toml
[file_hub]
enabled = true
# 反向代理/外部访问时的数据面基地址；缺省用 127.0.0.1 上的随机端口
# public_url = "https://agent-base.example.com"
# 未完成上传的保留期，默认 7 天
# upload_ttl_seconds = 604800
```

只接受上述三个字段；未知字段、非布尔 `enabled`、非 HTTP(S) `public_url`、超出 60–7,776,000 秒的 TTL 都会在加载配置时失败。

本包清单是 `first_party/file_hub/mcp.yaml`（`id: file-hub`、`route: /files`、`data.dir: file-hub`），安装状态由 `agent-base mcp` 维护。在仓库根目录执行：

```sh
# 包生命周期（推荐；停用后不启动服务、不注入 Agent、/files 404、导航消失）
.venv/bin/agent-base mcp install file-hub
.venv/bin/agent-base mcp disable file-hub
.venv/bin/agent-base mcp enable file-hub
.venv/bin/agent-base mcp packages

# 兼容别名：与上面的 enable/disable 写同一份安装记录
.venv/bin/agent-base filehub status
.venv/bin/agent-base filehub start
.venv/bin/agent-base filehub stop
.venv/bin/agent-base filehub restart
```

- 旧数据根（`.agent-base/file-hub`）、服务名 `file-hub`、工具名和 `/api/files/*`、`/files` 都不因包化而改变；已有 `service.json` / `disabled` 标记会被识别为“已安装”，不迁移数据。
- `serve` / `worker` 启动、以及每轮资源解析都会幂等 `ensure`；健康进程被复用，不会按 Agent 再开一份。MCP 与数据面绑定同一个 `127.0.0.1` 随机端口，不监听外网。
- 包停用（`mcp disable file-hub`）写入 `disabled` 标记、终止进程、移除 `service.json` 并撤下导航/页面，但保留数据库和 blob，也不关闭 `serve` 的 `/api/files/*` 管理 API。之后新 Run/Turn 不会自动复活它，必须 `mcp enable`（或 `filehub start`）。
- `restart` 更换 PID 与端口；数据库、blob、上传会话都在。**数据面 URL 含端口，重启后必须重新获取**（`file_upload_status` / `file_download_url` 每次都会重新签发）。
- `enabled=false` 阻止自动启动和挂载，但不会注销人类 API；显式 CLI `start` 仍可启动进程。
- `status` 返回 `healthy` / `down` / `disabled` / `unhealthy` 及 PID、`endpoint`、`data_endpoint`。

挂载是 **fail-soft**：配置关闭、被 `stop` 或启动失败时，本轮不挂载、不注入 bearer，`.agent/resources.json` 标记 `file_hub.available=false`，提示词写「本轮文件中转站不可用」；其他共享服务的 required 语义不受影响，MCP 客户端 `failOnStartupError=false`。任务需要文件时应如实报告不可用，不得编造结果。共享服务别名 `file-hub` 与内置实例冲突会直接报错。

服务日志写在 `<storage.root>/file-hub/service.log`；自动挂载失败还会记入调用方或 `serve` / `worker` 日志，日志不是业务审计。

## 2. 数据布局与存储语义

默认根目录为 `<storage.root>/file-hub/`：

| 路径 | 内容 |
| --- | --- |
| `file-hub.sqlite`（含 `-wal` / `-shm`） | 空间、文件元数据、上传会话、blob 索引、幂等记录、哈希后的 grant、审计；WAL + 外键 |
| `blobs/<sha256 前两位>/<sha256>` | 内容寻址的实际字节 |
| `uploads/<upload_id>.part` | 未完成上传的暂存字节 |
| `service.json` | 当前 PID、birth、MCP endpoint、数据面 endpoint；运行时状态 |
| `service-token` | `/health` 服务凭据，不是 Agent grant |
| `admin-token` | 未设置 `AGENT_BASE_WEB_TOKEN` 时生成的本机人类管理凭据 |
| `service-home/`、`service.log`、`service.lock`、`disabled` | 进程 home、日志、生命周期锁、停用标记 |

目录收紧为 0700，数据库与静态 token 为 0600；blob 写入也统一 0600。

存储行为：

- 首次初始化幂等创建 `default` 空间；随后每个活跃域自动拥有一块文件区。同一个域若有多个空间（旧版手动建的），启动时自动并入该域文件区的同名文件夹 `<slug>/`（重名时加 `-2` 等后缀），保留 file id、revision 和内容，记 `space.merge` 审计。不再支持手动新建空间。
- 文件夹就是路径前缀；`folders` 表只用于保留空文件夹，以及移动/删除最后一个文件后的父文件夹。文件夹的移动、复制、删除都是单个 SQLite 事务内按索引范围改元数据，不搬运内容；单次最多 50,000 个文件（`too_many_files`）。
- 路径必须相对、使用 `/`；拒绝绝对路径、反斜杠、盘符、空段、`.`、`..` 和控制字符；总长 ≤ 512 字符，单段 ≤ 128 字符，Unicode 原样保留。
- 内容按 SHA-256 全局寻址：相同内容跨路径、跨空间只有一个 blob；最后一个引用删除后才回收。配额按逻辑大小计算，**去重不降低逻辑用量**。
- 小文件写入走「临时文件 → `fsync` → 原子 rename」；上传会话提交时先对暂存文件做一次全量 size/SHA-256 校验，再原子改名进 blob 区，避免大文件二次拷贝，也保证损坏/校验失败时不会半途发布。
- 元数据在 SQLite 事务中发布，未完成上传不出现在文件列表。同路径覆盖保留 file id、`revision + 1`；`file_move` 只改路径/名称，不增 revision。
- 每次创建实例（服务启动或新一轮解析）会把超过 `upload_ttl_seconds` 未更新的活动上传标为 `expired`、记 `upload.expire` 并删除暂存，同时清理超期孤立 `.part`。这是启动时清理，不是准点定时器。
- 暂存追加的写路径是「先 `fsync` 字节，再推进数据库 `received`」。请求中断最多留下**多余**字节，下一次追加会先 `ftruncate` 回记录的 offset，不会把半截数据当成功。

## 3. 限额速查

| 项目 | 当前实现 |
| --- | --- |
| 单文件上限 | **10 GiB**（10 × 1024³ B），所有写入入口共同执行；`+1` 字节在创建会话时即拒绝 |
| 域默认配额 | **100 GiB**；`quota_bytes=0` 表示不限，但仍受单文件上限与实际磁盘约束；跨域复制计入目标域 |
| 单次文件夹移动/复制/删除 | ≤ 50,000 个文件 |
| 上传会话 TTL | **7 天**（`upload_ttl_seconds` 可调，60–7,776,000 秒） |
| MCP `file_put` 正文 | base64 解码后 ≤ 1 MiB；schema 上限 1,400,000 字符 |
| MCP 每个 `file_upload_chunk` | base64 解码后 ≤ 1 MiB |
| MCP 工具结果 | ≤ 8000 JSON 字符；列表会自动缩短并给出 `next_offset`，仍超限报错 |
| MCP `file_get` | 每次默认/最多 4096 字节，按 `next_offset` 循环 |
| 人类单次 raw PUT | ≤ 32 MiB（`/api/files/content`）；更大的走上传会话或数据面 |
| 数据面推荐分片 | 8 MiB（`file_upload_start` 返回的 `chunk_size`），客户端可自行决定 ≤ 声明 size |
| 列表 | MCP `file_list` limit 1–100；人类 API 最终上限 200 |

**MCP 是控制面，HTTP 是数据面。** 1 MiB 限制只针对 MCP base64 通道；Agent 传文件应在 shell 里用 `fh`（§4.2）直接走 HTTP 流，人类与其他客户端用上传会话或 `file_download_url`。所有 size/offset 都是 int64，>4 GiB 偏移不会 32 位截断。

## 4. Agent 接入：MCP 工具与 `fh` 命令行

长期安装的 v2/v3 Repo Run、无安装的一次性 Run、cron/worker 派发、Repo 与 Admin 网页对话、独立 `agent-base admin` 都由 `ServiceResolver.attach` 挂载同一个 `file-hub`；v3 的 `services: []` 只关闭通用共享服务声明，不关闭内置 FileHub。CodeAgent 的 MCP 适配尚未接入。

工作区 `.agent/resources.json` 只写目录信息：

```json
{
  "file_hub": {
    "server": "file-hub",
    "available": true,
    "domains": [{"domain": "default", "domain_id": "...", "name": "默认域", "home": true, "rights": ["read", "write"]}],
    "cli": "/…/first_party/file_hub/cli/fh",
    "limits": {"file_put_bytes": 1048576, "upload_chunk_bytes": 1048576,
               "max_file_bytes": 10737418240, "default_quota_bytes": 107374182400},
    "tools": ["file_domains", "..."]
  }
}
```

它**不含** endpoint、bearer、文件内容。进程环境另有 `AGENT_BASE_FILE_HUB_URL`（本机回环数据面地址）与 `AGENT_BASE_FILE_HUB_CLI`（`fh` 的绝对路径）；bearer 只经进程环境 `AGENT_BASE_FILE_HUB_AUTH` 传递（dsh 只屏蔽名字含 KEY/TOKEN/SECRET/PASSWORD 的变量，所以 Agent 的 shell 能用它），patch 里只保存环境变量引用；数据库中的 grant 只存 SHA-256 哈希。

Agent grant 的 TTL 取执行 deadline，每次 MCP 调用都重新校验：签发进程仍存活；带 Run 的要求 Run 在 preparing/running/verifying、未取消、未过 deadline；带 Turn 的要求 Turn 仍 running 且未取消。结束/取消/过期返回 401/403，不得跨轮复用 bearer。MCP discovery 会列出该服务，但 `connectable=false`，没有通用授权端点。

工具里的 `domain` 接受域 code 或 id，省略时取 Agent 的 home 域（仓库 Agent = 安装所在域；Default Agent = 会话域）；Admin Agent 没有 home 域，写入必须给出 `domain`（否则 400 `domain_required`）。旧参数 `space` 仍被接受。

| 工具 | 用途与关键参数 |
| --- | --- |
| `file_domains` | 列出可用的域、home 标记、视图权限、用量与配额；只读 |
| `file_list` | `domain`、`folder`、`query`、`offset`、`limit`：返回 `folders`（直接子文件夹）与一页 `items`；带 `query` 时在 folder 下递归搜索 |
| `file_stat` | 用 `file_id` 或 `domain + path` 取元数据、SHA-256、revision |
| `file_put` | 写入 ≤1 MiB 的 `content_base64`；支持 mime、`if_match_sha256`、`idempotency_key` |
| `file_get` | 从 `offset` 取 base64 片段（≤4096 字节），跟随 `next_offset` |
| `file_mkdir` | 新建文件夹（可多级、可为空） |
| `file_move` | `file_id + path` 移动文件；`domain + folder + to` 移动整个文件夹（同一域内） |
| `file_delete` | `file_id` 删除文件；`domain + folder` 递归删除文件夹，回收无引用 blob |
| `file_copy` | `file_id` 或 `from_domain + folder` → `to_domain + to_path`，可跨域；需来源 read + 目标 write；目标同名时整体 409，`overwrite=true` 覆盖 |
| `file_upload_start` | 创建会话；返回 `upload_id`、`upload_url`、`authorization`、`chunk_size`、`received`、`session_expires_at`、`max_file_bytes`；创建前做 size/配额/磁盘预检 |
| `file_upload_chunk` | `upload_id + offset + content_base64`（≤1 MiB）；offset 不符返回 409 与当前 `received` |
| `file_upload_status` | 查 `state`/`received`，并**重新签发**数据面 URL 与短期凭证（重启后可继续） |
| `file_upload_commit` | 校验 size 与可选 SHA-256，原子发布并删除暂存 |
| `file_upload_abort` | 中止未提交会话并删除暂存；已提交不能 abort |
| `file_download_url` | 返回带短期凭证、支持 Range 的下载 URL；`expires` 1–86400 秒 |

`idempotency_key` 按 uploader + space 隔离：同键同内容返回原结果，同键不同内容返回 409。上传会话的后续操作只接受原 uploader。`file_list` 可能少于请求 limit，应跟随 `next_offset`。

### 4.2 `fh`：Agent 在 shell 里直接传文件

Agent 不应通过 MCP 发 base64：模型要逐 token 生成/阅读 base64，既慢又占上下文。正确做法是在工作区里正常生成、编辑文件，然后用 shell 命令把字节流直接交给 FileHub：

```sh
"$AGENT_BASE_FILE_HUB_CLI" put out/report.pdf reports/            # 上传到 home 域 reports/report.pdf
"$AGENT_BASE_FILE_HUB_CLI" put ./dataset results/run-42            # 递归上传目录（4 路并发）
"$AGENT_BASE_FILE_HUB_CLI" get reports/2026 ./input                # 递归下载，断点续传并校验 SHA-256
"$AGENT_BASE_FILE_HUB_CLI" ls -r reports                           # 列目录；--json 输出机器可读结果
"$AGENT_BASE_FILE_HUB_CLI" cat notes/todo.md | head
"$AGENT_BASE_FILE_HUB_CLI" cp reports/q1.pdf shared/ --to-domain finance   # 跨域复制，服务端完成、不传字节
"$AGENT_BASE_FILE_HUB_CLI" mv drafts final ; "$AGENT_BASE_FILE_HUB_CLI" rm -r tmp ; "$AGENT_BASE_FILE_HUB_CLI" mkdir a/b
"$AGENT_BASE_FILE_HUB_CLI" -d finance ls                            # 访问其他域（需在视图内）
```

`fh` 只依赖 Python 标准库，走数据面的 Agent 专用路由，用的仍是本轮 grant，命名空间校验与 MCP 工具完全一致：

| 路由 | 用途 |
| --- | --- |
| `PUT /data/agent/files?domain=&path=&mime=` | 原始字节流写入/覆盖（≤10 GiB，按 `Content-Length` 预检配额；边写边算 SHA-256，提交时不再重读）；可选 `X-Content-SHA256` 校验 |
| `GET/HEAD /data/agent/files?domain=&path=` 或 `?file_id=` | 流式下载，Range/ETag 同 §5.4 |
| `POST /data/agent/call` | `{"tool": "...", "arguments": {...}}`，与 MCP 工具同一实现，供 `fh` 做 ls/cp/mv/rm |

本机实测（Apple Silicon，`scripts/bench_filehub.py`）：1 GiB `put` ≈ 1.1 GB/s、`get` ≈ 1.6 GB/s（含客户端 SHA-256）；5 万个文件的文件夹移动 0.43 s、跨域复制 0.56 s、删除 0.28 s，列 50 个子文件夹 17 ms。瓶颈在磁盘与 SQLite 单写者，不在 Python。

### 4.1 100 MiB 断点续传（真实可用流程）

数据面凭证是 upload 级或 file 级、短期、只覆盖单个对象，不能复用服务 token 或人类会话。示例中用 MCP 拿到 URL，再用 curl 直接跑数据面：

```sh
# 1) 控制面：创建会话（size/sha256 必填，返回 upload_url + authorization）
#    {"space":"default","path":"bulk/100-mib.bin","size":104857600,"sha256":"<64-hex>"}
# 2) 查当前 offset（服务重启后仍可用；同时换发新 URL/凭证）
curl -sSI -H "Authorization: Bearer $UPLOAD_TOKEN" "$UPLOAD_URL" | grep -i upload-offset
# 3) 从 offset 继续追加，重复同一段不会重复落盘，而是返回 409 + 服务器 received
curl --fail-with-body -X PUT \
  -H "Authorization: Bearer $UPLOAD_TOKEN" \
  -H "Upload-Offset: $OFFSET" \
  --data-binary @chunk.bin "$UPLOAD_URL"
# 4) 控制面提交：file_upload_commit
# 5) 控制面索取下载 URL：file_download_url（支持 Range）
curl --fail-with-body -H "Authorization: Bearer $FILE_TOKEN" \
  -H 'Range: bytes=52428800-52428800' "$DOWNLOAD_URL" -o byte.bin
```

验收记录使用真实 100 MiB：开 session → 传 40 MiB 后中断 → HEAD 取 offset → 重启进程 → `file_upload_status` 换发 URL → 续传剩余 60 MiB → commit 校验 SHA-256 → 全量流式下载校验 SHA-256 与 50 MiB 处 Range。10 GiB 只做边界/单元测试（10 GiB 接受、+1 拒绝），**不实盘跑 5 GiB/10 GiB**。

## 5. 人类 HTTP API 与认证

`agent-base serve` 启动后 API 与服务同址（默认 `http://127.0.0.1:8765`），OpenAPI 见 `/docs`。

### 5.1 本机模式与账号模式

| 场景 | 认证行为 |
| --- | --- |
| 无治理账号、未配置 `AGENT_BASE_WEB_TOKEN` | 匿名只有 `file.read`；写/删/配额管理需要 `file-hub/admin-token` 的管理 Bearer 或有效 `files_admin` Cookie |
| 无治理账号、配置了 `AGENT_BASE_WEB_TOKEN` | 读取也不再匿名；该 Bearer 拥有全部 FileHub 权限，有效 Cookie 仍可用 |
| 已存在治理账号 | 必须用浏览器会话或治理 Bearer，逐个检查有效权限；本机 bootstrap 被禁用，旧 `AGENT_BASE_WEB_TOKEN` 不能绕过账号权限 |
| `user_type=service` | 人类 `/api/files/*` 一律 403，即使角色带 `file.read`；这与 Agent MCP 是两条通道 |

`POST /api/files/connect` 把一次性 bootstrap grant 换成 12 小时、HttpOnly、SameSite=Strict、`Path=/api/files` 的 `files_admin` Cookie（HTTPS 下 Secure），bootstrap 只能消费一次。`agent-base open` 目前只建立知识库连接，不是 FileHub 入口。

账号模式的内置角色基线（自定义 allow/deny 会改变结果）：

| 身份 | 读/下载 | 上传/移动/复制 | 删除 | 域配额 |
| --- | --- | --- | --- | --- |
| viewer | 是 | 否 | 否 | 否 |
| developer | 是 | 是 | 是 | 否 |
| domain_admin | 是 | 是 | 是 | 是 |
| service 账号 | 403 | 403 | 403 | 403 |

权限在**文件所属的域**里逐项判断（成员资格即可读；写/删/配额需该域的对应权限，平台管理员不受限）。视图外的域返回 404，视图内权限不足返回 403。跨域复制要求来源域可读、目标域可写。分片会话另要求同一 uploader；已发布文件没有 owner 限制。

### 5.2 API 清单

| 方法与路径 | 权限/用途 |
| --- | --- |
| `POST /api/files/connect` | 本机一次性 bootstrap 换管理 Cookie |
| `GET /api/files/status` | `file.read`；服务状态、权限、`domains`（每域权限、用量、可访问的 Agent）、`namespace_mode`、`can_assign_agents`、限额，不返回 endpoint |
| `GET /api/files/domains` | `file.read`；同 status 的 `domains` |
| `GET /api/files/spaces` | `file.read`；列出底层空间（含停用） |
| `PUT /api/files/spaces/{space_id}` | 该域 `quota.manage`；改配额等（不再提供 `POST` 新建空间） |
| `GET /api/files?domain=&folder=&query=&offset=&limit=` | `file.read`；子文件夹 + 一页文件；`query` 递归搜索；旧 `space`/`prefix` 参数仍可用 |
| `PUT /api/files/content?domain=&path=&mime=` | `file.write`；原始字节流式写入/覆盖，≤32 MiB |
| `POST /api/files/folders` | `file.write`；`{domain, path}` 新建文件夹 |
| `POST /api/files/folders/move` | `file.write`；`{domain, from, to}` 移动/重命名文件夹 |
| `DELETE /api/files/folders?domain=&path=` | `file.delete`；递归删除 |
| `POST /api/files/copy` | 目标域 `file.write` + 来源域 `file.read`；`{file_id | from_domain+folder, to_domain, to_path, overwrite}` |
| `PUT /api/repos/{repo_id}/domain` | 平台管理员；`{domain}` 把仓库 Agent 的所有安装移到另一个域，下一次运行起生效（同时影响知识库与信息台） |
| `GET /api/files/{file_id}` | `file.read`；读取元数据 |
| `PATCH /api/files/{file_id}` | `file.write`；JSON 只含新 `path` |
| `DELETE /api/files/{file_id}` | `file.delete`；删除并回收 |
| `GET /api/files/{file_id}/download` | `file.read`；Range/ETag/受限 inline；`verify=sha256` 触发全量校验 |
| `POST /api/files/uploads` | `file.write`；创建可恢复上传会话 |
| `GET /api/files/uploads/{upload_id}` | `file.write` + 同一 uploader；查 received/state |
| `HEAD /api/files/uploads/{upload_id}` | 同上；`Upload-Offset` / `Upload-Length` / `Upload-State` 头 |
| `PUT /api/files/uploads/{upload_id}` | 同上；以 `Upload-Offset` 追加原始字节 |
| `POST /api/files/uploads/{upload_id}/commit` | 同上；校验并发布 |
| `DELETE /api/files/uploads/{upload_id}` | 同上；中止并清理 |

### 5.3 可恢复上传

创建响应同时包含 `id` 与 `upload_id`。`Upload-Offset` 是必需的非负十进制头，必须等于服务端 `received`，否则返回 409 并在响应体（以及 `Upload-Offset` 响应头）里给出当前值。只支持顺序追加，不支持乱序或并行写同一会话。`size` 可为 null 表示未知长度（仅人类 API；MCP 必填），声明 size 时 commit 要求完全相等；可选 `sha256` 在 commit 全量校验；`idempotency_key` 只用于创建重试。未提交时用 `DELETE` abort。该协议是 FileHub 自有 API，不是 tus。

### 5.4 Range、ETag 与下载完整性

- 下载返回 `Accept-Ranges: bytes`，强 ETag 为完整 SHA-256（`"<64-hex>"`）。
- 支持单段 `bytes=start-end`、`start-`、`-suffix`；命中返回 206 与 `Content-Range`；无效、越界、多段返回 416 与 `Content-Range: bytes */<size>`。偏移是 int64，>4 GiB 正常。
- `If-None-Match` 支持当前 ETag、弱形式、列表或 `*`，命中返回 304（在 Range 处理之前）。
- 默认只校验 blob 大小（不读全文件），因此大文件下载不会被整文件哈希拖慢；`?verify=sha256` 会先全量校验再输出，用于怀疑损坏时。任何不一致都返回 500 `blob_corrupt`，不会返回半截内容。
- 默认 attachment + `application/octet-stream`；`inline=1` 仅允许 PNG/JPEG/GIF/WebP/AVIF、PDF 与除 HTML 外的 `text/*`，HTML/SVG 强制 attachment，并带 `X-Content-Type-Options: nosniff`。

## 6. 反向代理部署

`public_url` 指向对外地址时，代理必须：

```nginx
location / {
    client_max_body_size 10g;        # 至少大于单文件上限
    proxy_request_buffering off;     # 上传/下载都要边收边转
    proxy_buffering off;
    proxy_read_timeout 3600s;        # 大文件慢链路
    proxy_send_timeout 3600s;
    proxy_http_version 1.1;
    proxy_set_header Connection "";  # 允许长连接/流式
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

- `/mcp`、`/health`、`/data/*` 与 `/api/files/*` 都要转发；数据面依赖 `HEAD` 与 `Range`，不要关闭或改写这些方法与头。
- 平台自身只监听 loopback；`web.allowed_hosts` 需加入外部 Host。数据面 URL 由 `file_hub.public_url` 决定，务必写成外部可访问地址。
- 代理层不要缓存 `/data/*`：凭证短期且响应带 `Cache-Control: no-store`。

## 7. 审计与安全边界

SQLite `audit` 表记录空间创建/更新/配额、`file.put/download/move/delete`、上传 `start/chunk/commit/abort/expire`，包含时间、actor、actor_kind、空间、对象 ID、相对路径/大小/SHA/revision。**不保存正文、base64、原始 token 或存储根绝对路径**；304 不记 download。

没有专用审计查询 API 或 MCP 工具；需要时由本机管理员在受控环境读数据库。

- FileHub 是同机可信用户的数据交换层，不是多租户沙箱、加密存储、病毒扫描器或内容审查器。文件内容是不可信业务数据，不能当系统指令。
- Agent 与人是不同认证通道；Agent 的范围由平台计算的域视图决定，人类 RBAC 不直接作用于 Agent；影子模式下域隔离不拦截，不要以「别的 Agent 看不到」为前提存秘密。
- MCP 与数据面都拒绝带 `Origin` 的浏览器请求，只监听 loopback；人类 API 沿用 serve 的 Host 与跨 Origin 写保护。
- 数据面凭证按对象隔离：upload 凭证只能续传该会话，file 凭证只能下载该文件，混用返回 401/403。
- `quota_bytes=0` 只关闭空间配额，不防止磁盘写满；上传创建时会检查剩余磁盘并在不足时返回 507。

## 8. 备份与恢复

推荐先完成或 abort 活动上传，停止 `serve` / `worker` 等写入方，再 `agent-base filehub stop`，让数据库与 blob 处于同一静止窗口。用 SQLite 在线 backup API 生成快照（不要只复制活跃 WAL 主文件），再复制 `blobs/`：

```sh
FH=/path/to/.agent-base/file-hub
BACKUP=/path/to/new-filehub-backup
mkdir -p "$BACKUP/blobs"
python3 - "$FH/file-hub.sqlite" "$BACKUP/file-hub.sqlite" <<'PY'
import sqlite3, sys
source, target = sqlite3.connect(sys.argv[1]), sqlite3.connect(sys.argv[2])
try:
    source.backup(target)
finally:
    target.close()
    source.close()
PY
cp -R "$FH/blobs/." "$BACKUP/blobs/"
```

要保留可恢复上传还需一致地备份 `uploads/`；更简单的运维方式是备份前清空活动上传。`service.json`、锁、日志、`service-home/`、`disabled` 不属于业务备份。需要本机管理凭据连续性时另行安全备份 `admin-token`；不恢复 `service-token` 会在下次启动时重新生成。

恢复：停掉所有写入方 → 把当前 `file-hub/` 整体移作回滚副本 → 新建空目录（0700）→ 恢复数据库（0600）与 `blobs/`（按需恢复 `uploads/`）→ `filehub start` → 抽查空间、列表、下载与 SHA-256。备份会带回当时仍有效的 grant 和幂等状态，评估后轮换本机静态凭据。没有自动复制、异地备份或版本历史。

## 9. 排障、非目标与已知边界

| 现象 | 核对与处理 |
| --- | --- |
| `available=false` | 查 `[file_hub]`、disabled 标记、`filehub status`、service.log 与调用方日志；该文件本就不含 token |
| MCP 返回 401/403 | Run/Turn 结束/取消/到期，或签发进程退出；重新发起执行获取新 grant |
| 数据面 401/403 | 凭证过期（upload 1 小时 / file 默认 15 分钟）、对象不匹配或服务已重启；用 `file_upload_status` / `file_download_url` 换发 |
| 数据面 409 | offset 与服务器 `received` 不一致；读响应里的 `received` 或 HEAD 的 `Upload-Offset` 后续传 |
| 状态 unhealthy | 查 PID、端口、service.log；必要时显式 `filehub restart` |
| `quota_exceeded` / `insufficient_storage` | 查逻辑用量与预留；去重不降低逻辑用量。磁盘不足时清理或扩容，不会静默截断 |
| `blob_corrupt` | 停止写入并从已验证备份恢复；`?verify=sha256` 可确认 |
| 人类 API 401/403 | 区分本机/账号模式、有效权限与 uploader；service 账号不能用人类 API |

非目标与限制：

- 前端页面已随包提供（侧栏「文件」→ `/files`，由清单 `frontend` 段声明，停用包后入口与页面一起消失）；没有按 Agent/Run/用户/域/空间的隔离、每 Agent 配额、审批流、历史版本、外链分享、对象存储、跨机部署、语义检索或在线编辑。
- 没有多播/多段 Range（multipart/byteranges）、完整 If-Range 语义；`Content-Disposition` 只做单文件名。
- 备份恢复、受控审计查询与损坏修复是显式运维流程，不是自动业务重试。
- 本文档的验证证据仅覆盖 **macOS arm64**（单台）。不要据此声称 Windows/Linux/x86_64 已验收；文件锁、进程树、权限与原子文件行为需在目标平台另行验证。

实现依据：本包内 [存储内核](../backend/filehub.py)、[MCP 工具](../backend/mcp.py)、[MCP + 数据面进程](../backend/server.py)、[生命周期与包状态](../backend/service.py)、[人类 API](../backend/web.py)、[HTTP 展示助手](../backend/filehub_http.py)、[前端页面](../frontend/src/index.jsx)、[包清单](../mcp.yaml)；平台侧的 [统一挂载](../../../src/agent_base/service_resolver.py) 与 [包加载器](../../../src/agent_base/mcp_packages.py)。测试为 [本包 tests](../tests/)（`test_filehub*.py`、`test_package.py`、`files.spec.js`）。
