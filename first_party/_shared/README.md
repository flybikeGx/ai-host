# `_shared`：第一方 MCP 的共享实现

本目录只放跨包共享、且不属于某个 MCP 业务域的实现。包之间不得互相 import；需要复用的代码先进入这里。

D2 已抽取 `frontend/api.js`（同源 JSON API client，`credentials: same-origin`、401/403 派发 `app:auth-required`），主应用与知识库包共同使用。其余共享层按需在 D3/D4 抽取：

| 目录 | 内容 | 来源 |
| --- | --- | --- |
| `frontend/` | 设计 token、基础样式、壳组件、Markdown 渲染、API client、Playwright helper | 已抽取 `api.js`；`style.css`/`auth.css`/Markdown 配置仍由宿主 SPA 持有 |
| `python/` | 清单校验、服务进程/健康探测公共实现、状态文件读写 | `mcp_packages.py` 的稳定接口；进程适配器暂在各包 |
| `tests/` | 共享测试夹具（登录、导航、临时状态根） | 根 `conftest.py`、`first_party/*/tests` |

约束：

- 不复制业务页面/业务存储；`_shared` 不依赖任何一个具体包。
- 前端共享代码不是 npm 包，用相对路径 import；不发布到公共 registry。
- 后端共享代码不替包做授权决策；权限仍由平台 API 和现有绑定/grant 校验。
