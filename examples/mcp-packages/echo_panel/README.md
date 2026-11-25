# Echo Panel（第三方 MCP 包示例）

最小第三方 Streamable HTTP MCP 包，位于 `first_party/` 之外，用于验证 `mcp.yaml` 清单、按需安装、沙箱前端与能力票据契约**不是第一方特例**。

## 特性

- 清单：`mcp.yaml`（`frontend.mount: static-iframe`、`standalone: true`、`permissions.session: capability-token`、`installation.default: available`）；
- 服务：`server.py` 绑定本地回环端口，使用平台生成的 `<data>/service-token` 与短期 HMAC grant，拒绝浏览器 `Origin`，数据保存在 `<data>/echo-panel.sqlite`；
- 前端：`frontend/dist/{index.html,app.js}` 由平台托管在 `/_mcp-ui/echo-panel/`，以 `sandbox="allow-scripts allow-forms"`（无 `allow-same-origin`）嵌入 `/apps/echo-panel`，通过 `postMessage` 接收短期能力票据，并携带 `X-MCP-Capability` 调用 `/api/mcp/ui/echo-panel/*`。

## 安装与运行

```sh
agent-base mcp validate examples/mcp-packages/echo_panel
agent-base mcp install examples/mcp-packages/echo_panel
agent-base mcp status echo-panel
# 停用（服务停止、页面 404、数据保留）
agent-base mcp disable echo-panel
# 重新启用 / 卸载
agent-base mcp enable echo-panel
agent-base mcp uninstall echo-panel
```
