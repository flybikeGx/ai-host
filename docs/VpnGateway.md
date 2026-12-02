# Agent Base 共用 VPN 网关

Agent Base 用同一个 Windows 私网 IPv4 地址访问两个服务。

| 地址 | 服务 |
| --- | --- |
| `http://<IP>:32000/v1` | 已有的 OpenAI 兼容模型服务 |
| `<IP>:31080` | Windows 上的 GOST SOCKS5 代理 |

LLM 请求直达 32000。Agent 的业务请求先直连目标，仅在建连失败时通过 31080 重试。Windows 上的 GOST 再经 Windows 自己的 VPN 路由连接目标。

## 配置 Agent Base

在部署正在使用的 TOML 中，将下面的字段合并到现有 `[runtime]`，并增加对应的 provider。示例为 dsh 内置的 pi-ai 适配器，地址和模型 ID 均需换成实际值。

```toml
[runtime]
vpn_gateway_ip = "192.0.2.20"
provider = "vpn-openai"
model = "actual-model-id"

[providers.vpn-openai]
api = "openai-completions"
use_vpn_gateway = true
# 模型服务要求 API Key 时，引用启动环境中的变量名：
# api_key_env = "VPN_LLM_API_KEY"

[[providers.vpn-openai.models]]
id = "actual-model-id"
reasoning_efforts = false
```

如果现有 `[runtime]` 显式设置了 `effort`，只有模型条目声明支持该推理档位时才保留它。修改 `runtime.vpn_gateway_ip` 会同时更新两个端点。配置变更后重启 Agent Base 进程，再新建 Run 或对话。已存在的 Run 和对话沿用创建时的配置快照。仅需代理时可以配置 IP 并继续选择原有模型 provider。

Agent Base 在配置了网关的 Run、Web 对话和命令行 Admin 对话中提供[基础 Skill](../src/agent_base/skills/vpn-proxy-fallback/SKILL.md)和 `NAT_RELAY_PROXY`，仓库无需额外声明 Skill。部署方为使用代理的 Agent 运行环境提供认证文件路径。文件只对该账号开放（Linux 上可设为 `0600`）。

- SSH 和 TCP 探测需要安装 Nmap 的 `ncat`，并设置 `NAT_RELAY_SSH_AUTH_FILE`。文件中只放一行 `用户名:密码`。
- HTTP(S) 设置 `NAT_RELAY_CURL_CONFIG`，指向仅包含 `proxy-user = "用户名:密码"` 的 curl 配置文件。

## 在 Windows 部署 GOST

1. 连接需要访问的 VPN。在 Windows 用下面的命令核对目标所选路由，并测试业务端口。对每个实际目标 VPN 网段选择一个已知服务验证。

   ```powershell
   Find-NetRoute -RemoteIPAddress 10.40.0.9
   Test-NetConnection 10.40.0.9 -Port 22
   ```

2. 下载并解压适合 Windows 架构的 [GOST v3 官方发行包](https://github.com/go-gost/gost/releases)。复制 [配置示例](../config/gost-windows.example.yaml) 为 `gost-windows.local.yaml`。将监听地址改为 `runtime.vpn_gateway_ip` 对应的 Windows 网卡地址并保留端口 `31080`，填写 Windows 实际看到的 Linux 来源 IP、允许到达的目标 CIDR 和随机代理密码。

3. 在普通 PowerShell 从文件所在目录启动 GOST。保持该进程和 Windows VPN 在线。

   ```powershell
   .\gost.exe -C .\gost-windows.local.yaml
   ```

GOST 的监听地址决定 Linux 从哪里接入。出站目标由 Windows 路由表按目标地址选择网卡，通常无需为每个目标 VPN 起一个 GOST 进程。若多个 VPN 使用相同目标 IP 且 Windows 只能为该 IP 选一条路由，此配置也只能走 Windows 选中的路径。模型服务应独立监听该地址的 32000。

Linux 必须能主动连到 Windows 的 31080 和 32000。防火墙或 VPN 禁止入站时，需管理员放行 Linux 来源或提供可达的私网地址。标准 SOCKS5 的用户名和密码在协议层没有加密，应在已有可信加密 VPN 内使用。模板中的 GOST 源地址限制和目标 CIDR 白名单仍然生效。[GOST SOCKS5](https://gost.run/en/tutorials/protocols/socks/) · [来源限制](https://gost.run/en/concepts/admission/) · [目标限制](https://gost.run/en/concepts/bypass/)

## 验收

在 Agent 的实际 Linux 账号或容器内运行，把示例 IP 换成配置地址。

```sh
ncat -z -w 5 192.0.2.20 31080
curl -q --noproxy '*' --connect-timeout 5 -sS -o /dev/null -w '%{http_code}\n' \
  http://192.0.2.20:32000/v1/models
```

第一条检查代理监听端口。第二条的 HTTP 响应说明模型端口已连通。若返回 401，再用部署时配置的凭证做实际模型调用。随后让 Agent 按基础 Skill 连接一个只能从 Windows VPN 到达的已知 SSH 或 HTTP 端口，观察其直连失败后切换到 SOCKS5。原生 ICMP `ping` 继续走直连。代理路径的可用性通过实际业务 TCP 端口确认。
