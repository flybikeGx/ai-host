# 文件中转站包

`id: file-hub`，包含存储内核、Streamable HTTP MCP 控制面、HTTP 数据面、人类管理 API、SPA 页面、测试与文档。包化后对外契约不变：

- 页面 `/files`、人类 API `/api/files/*`、数据面 `/data/*`；
- MCP 服务名 `file-hub`，工具 `file_spaces/list/stat/put/get/move/delete/upload_*/download_url`；
- 数据根 `.agent-base/file-hub`（`file-hub.sqlite`、`blobs/`、`uploads/`、`service.json`）。

```text
file_hub/
  mcp.yaml                  # 包清单：服务、前端、安装、权限
  backend/
    filehub.py              # SQLite 元数据、内容寻址 blob、上传会话、配额、审计、grant
    filehub_http.py         # HTTP 展示助手（Range/ETag/下载头）
    mcp.py                  # 13 个 MCP 工具契约与调用
    server.py               # 同一进程提供 MCP 控制面 + HTTP 数据面（-m 入口）
    service.py              # 单实例进程管理、健康探测、包状态适配器
    web.py                  # /api/files/* 人类 API 与 /data/* 数据面
  frontend/src/index.jsx    # 原 FilesPage.jsx
  frontend/src/files.css
  tests/                    # pytest + Playwright
  docs/FileHub.md
```

启动方式：`agent-base filehub start|stop|status|restart`，或 `agent-base mcp enable|disable file-hub`（两者写同一份安装记录）。清单与安装状态见 [docs/MCP_PACKAGE.md](../../docs/MCP_PACKAGE.md)，业务说明见 [docs/FileHub.md](docs/FileHub.md)。

停用会停止服务、撤下侧栏入口并让 `/files` 返回 404；数据库、blob 与上传会话保留，重新启用后恢复。管理 API `/api/files/*` 不随停用注销。
