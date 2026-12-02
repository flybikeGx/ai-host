---
name: vpn-proxy-fallback
description: 从 Linux Agent 访问经 Windows VPN 可达的已授权内网目标。SSH、HTTP(S) 或其他 TCP 服务直连出现网络错误时，使用部署方配置的 GOST SOCKS5 代理尝试一次。也用于按目标端口验证这条 TCP 路径。
---

先从 Agent 的实际执行环境直连目标的指定 TCP 端口。直连成功就继续使用直连。仅在 DNS 解析失败、连接被拒绝、无路由或确认是建连超时等网络错误时，才对已授权目标尝试代理。SSH 主机密钥变化、登录失败、TLS 校验失败、HTTP 鉴权或者其他应用响应应按原错误处理。对于上传、写操作或远程命令，只有确认请求尚未发出才可换路径重试。

Agent Base 根据 `runtime.vpn_gateway_ip` 设置 `NAT_RELAY_PROXY`，格式为 `IPv4:31080`。SSH 和 TCP 探测需要 Nmap 的 `ncat`。部署方将 `NAT_RELAY_SSH_AUTH_FILE` 指向只含一行 `用户名:密码` 的受保护文件，由子命令把凭证仅传给 Ncat。curl 读取 `NAT_RELAY_CURL_CONFIG` 指定的受保护配置文件，该文件只需配置 `proxy-user`。凭证由部署方提供，避免在命令行、日志或回复中显示。配置缺失时报告缺少的变量或工具。

代理端默认按 IPv4 CIDR 限制目标。使用已批准的 IPv4 地址。HTTPS 若依赖域名验证，保留原 URL，用 `--connect-to` 指定部署方确认的目标 IPv4 地址。SSH 若用 IP 替代已配置的主机名，保留已验证的主机密钥身份，例如使用对应的 `HostKeyAlias`。

执行同一个 TCP 操作时按需给单条命令加代理，不修改全局代理环境、系统路由或 SSH 主机密钥检查。以下 `10.40.0.9` 和域名都是示例，替换为获准目标。

```sh
# SSH 直连，保留原有用户名、端口和认证方式
ssh -o ConnectTimeout=5 -o ProxyCommand=none -o ProxyJump=none user@10.40.0.9

# 仅在直连建连失败后使用代理
ssh -o ConnectTimeout=8 \
  -o 'ProxyCommand=auth="$(cat "$NAT_RELAY_SSH_AUTH_FILE")" && NCAT_PROXY_AUTH="$auth" exec ncat -w 5 --proxy "$NAT_RELAY_PROXY" --proxy-type socks5 %h %p' \
  user@10.40.0.9

# curl 直连，显式忽略当前环境的代理
curl -q --noproxy '*' --connect-timeout 5 http://10.40.0.9:8080/health

# curl 代理，忽略环境中的 NO_PROXY，只影响本条命令
curl -q --config "$NAT_RELAY_CURL_CONFIG" --noproxy '' \
  --proxy "socks5h://$NAT_RELAY_PROXY" --connect-timeout 8 \
  http://10.40.0.9:8080/health
```

HTTPS 的代理命令可添加 `--connect-to service.internal:443:10.40.0.9:443 https://service.internal/health`，用它替换示例 HTTP URL。只需验证特定 TCP 端口时，使用 `(auth="$(cat "$NAT_RELAY_SSH_AUTH_FILE")" && NCAT_PROXY_AUTH="$auth" ncat -z -w 5 --proxy "$NAT_RELAY_PROXY" --proxy-type socks5 10.40.0.9 22)`。这里的 SOCKS5 是 TCP 代理，原生 ICMP ping 无法经这条路径转发，也不能把 TCP 测试的成功报告成 ICMP 成功。

一次代理尝试仍失败时，分别报告直连错误和代理错误。只有两段路径都已验证过，才能认定 Windows 端可访问目标。避免让失败触发额外的主机或端口探测。
