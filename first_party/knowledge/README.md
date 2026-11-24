# 知识库包

`id: knowledge`，包含后端存储、Streamable HTTP MCP server、人类 API、SPA 页面、测试与文档。对外契约在 D2 迁移后保持不变：

- 页面 `/knowledge`、API `/api/knowledge/*`；
- MCP 服务名 `knowledge`，工具 `knowledge_catalog/search/read/submit/submission_get/submission_list`；
- 数据根 `.agent-base/knowledge`（`knowledge.sqlite`、`service-token`、`service.json`）。

```text
knowledge/
  mcp.yaml                 # 包清单：服务、前端、安装、权限
  backend/
    knowledge.py           # SQLite 存储、版本、投稿、审计、grant
    migration.py           # 共享部署接管（内置知识服务）
    mcp.py                 # MCP 工具契约与调用
    server.py              # Streamable HTTP MCP 进程（-m 入口）
    service.py             # 单实例进程管理、健康探测、包状态适配器
    web.py                 # /api/knowledge/* 人类管理 API
  frontend/src/index.jsx   # 原 KnowledgePage.jsx
  frontend/src/knowledge.css
  tests/                   # pytest + Playwright
  docs/Knowledge.md
```

启动方式：`agent-base knowledge start|stop|status|restart`，或 `agent-base mcp enable|disable knowledge`。清单与安装状态见 [docs/MCP_PACKAGE.md](../../docs/MCP_PACKAGE.md)。停用会停止服务、撤下导航并让页面 404，数据与审计保留。
