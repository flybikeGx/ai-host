# SSO / OSS 代理登录独立目录

本目录集中内网统一登录（OSS）相关实现，是内外网代码同步时的**唯一差异目录**。

- `browser_login.py`：OSS 代理登录客户端（`OssProxyLoginManager`：生成 client_code →
  轮询 getToken → getUserDetail 取身份；pending 状态持久化到 store）。
- `web.py`：`/api/auth/oss/browser/start|status` 路由（平台侧只有这两个端点，SSO 回跳
  发生在 CodeAgent CLI 内网固定地址，不再回到平台）。
- `config.py`：`[oss]` 与 `[ldap]` 配置解析。`[oss]` 只要求 `endpoint`（CodeAgent CLI
  代理基址，会自动归一到 `…/codeAgentPro`）；`authorize_url` 默认使用内网 SSO 授权页，
  可显式覆盖；`client_id`/`scope`/`scope_resource` 有内网默认值。`[ldap]` 只要求 `host`
  与 `base_dn`（匿名、明文 389）。
- `ldap_directory.py`：企业 AD 目录查询（`EmployeeInfo` 数据类 + `LdapDirectory` 接口：
  连接 / 域账号查询 / 工号查询 / 关闭）。`getUserDetail` 缺部门/姓名时由
  `IdentityEnricher` 按 `w3account`（域账号）补全；`MockLdapDirectory` 供开发/测试。
- `mock_oss.py`：外网开发用模拟服务（SSO 授权页 + CodeAgent CLI 代理的
  callback/getToken/getUserDetail），假目录、假 token，不用于生产。

同步约定：

1. 内网版本可以整体替换本目录（例如换成真实 SSO 代理地址、不同 getToken/getUserDetail
   协议头），其余目录只依赖本目录导出的稳定接口；
2. 其他目录只能通过 `agent_base.sso` 的公开入口引用，不要直接改本目录以外的 OSS 逻辑；
3. 替换后至少运行 `tests/test_oss_oidc.py`、`tests/test_governance_oss.py`、`tests/test_web_auth.py`。

外网开发：

- 启动模拟服务：`python -m agent_base oss-mock --port 8890`（或 `agent-base oss-mock`）；
- 配置 `[oss]` 的 `endpoint` 指向它，并把 `authorize_url` 覆盖为
  `http://127.0.0.1:8890/ssoproxysvr/oauth2/authorize`；
- `agent-base oss-check` 可端到端自检 client_code 轮询流程。
