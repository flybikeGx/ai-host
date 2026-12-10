# 企业 SSO（OSS）+ AD 目录（LDAP）安装配置

`agent-base.toml` 在 `.gitignore` 里，不入库；本机安装后由 `agent-base init` 生成带注释的模板。企业内网要启用统一登录和部门映射，需要在生成的 `agent-base.toml` 里补上 `[oss]` 与 `[ldap]` 两段，本页给出可直接粘贴的完整配置与自动化写法。

## 1. 完整配置示例（直接粘贴）

```toml
# 企业内网统一登录（OSS）：CodeAgent CLI 代理 + client_code 轮询。
# 只配 endpoint 即可启用；回跳 / getToken / getUserDetail 路径由 endpoint 派生。
[oss]
endpoint = "https://codeagentcli.rnd.huawei.com/codeAgentPro"
# authorize_url 有内网默认值，只有反代/本地 mock 时才需要覆盖：
# authorize_url = "https://ssoproxysvr.cd-cloud-ssoproxysvr.szv.dragon.tools.huawei.com/ssoproxysvr/oauth2/authorize"
client_id = "com.huawei.devmind.codebot.apibot"
scope = "1000"
scope_resource = "devuc"

# 企业 AD 目录（LDAP）：OSS 登录后按工号/域账号补部门与姓名（匿名、明文 389）。
[ldap]
backend = "auto"        # auto | ado | ldap | mock；auto 按环境自动选
host = "china.huawei.com"
base_dn = "DC=china,DC=huawei,DC=com"
# port = 389
# use_ssl = false
```

> 注意：代理基址的路径段是 **`codeAgentPro`**（首字母小写 c、后跟大写 A，不是 `codAgentPro`）。写错时 `normalize_endpoint` 会做历史拼写归一，但新配置请直接用正确拼写。

## 2. `[oss]` 字段

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `endpoint` | 是 | CodeAgent CLI 代理基址，会自动归一到 `…/codeAgentPro`。只配它即可启用 OSS。 |
| `authorize_url` | 否 | SSO 授权页；默认用内网 `ssoproxysvr` 地址，本地 mock 时覆盖为 `http://127.0.0.1:8890/ssoproxysvr/oauth2/authorize`。 |
| `client_id` | 否 | 内网应用注册值，默认 `com.huawei.devmind.codebot.apibot`。 |
| `scope` | 否 | 默认 `1000`。 |
| `scope_resource` | 否 | 默认 `devuc`。 |

登录链路：平台生成 `client_code` → 浏览器跳 SSO 授权页 → SSO 回跳 CodeAgent CLI 内网固定地址 → 平台轮询 `getToken` → `getUserDetail` 取工号/部门/姓名。

## 3. `[ldap]` 字段

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `backend` | 否 | `auto`（默认）/ `ado` / `ldap` / `mock`。`auto` 按环境自动选：Windows + pywin32 → ADO；配了 host → ldap3；否则回落空 Mock。 |
| `host` | 是（ado/ldap 时） | AD 主机，如 `china.huawei.com`。`host` 为空不会选 ADO。 |
| `base_dn` | 是 | 如 `DC=china,DC=huawei,DC=com`。 |
| `port` | 否 | 默认 `389`（明文）。 |
| `use_ssl` | 否 | 默认 `false`；`true` 走 LDAPS 636。 |

目录取回三个属性：`displayName`（姓名）、`sn`（工号，8 位数字）、**`physicalDeliveryOfficeName`**（部门，不是 `department`）。

账号口径：域账号 `sAMAccountName` = 首字母 + 8 位数字（如 `t00123123`）；工号 `sn` = 8 位数字（不足左补 0）；域账号去掉首字母即工号。

后端选择细节：

- **ADO**（`backend=ado` 或 Windows + pywin32 的 `auto`）：`ADsDSOObject` 走当前 Windows 用户集成认证，**无需账号密码**，只在内网 Windows 生效；非 Windows 构造即报错防护。验证脚本见 `scripts/ado_probe/`（含适配文档）。依赖 `pip install pywin32`（已声明为 Windows-only 依赖）。
- **LDAP（ldap3）**（`backend=ldap` 或 mac/Linux 的 `auto`）：匿名绑定、明文 389，纯 Python，mac 可跑。
- **Mock**（`backend=mock` 或前两者不可用时的回落）：内存空目录，不触网、无假数据，补全退化为无操作，仅开发/测试用。

## 4. 安装时自动写入

`agent-base init` 只生成带注释的模板（`[oss]`/`[ldap]` 都是注释），不会自动启用。要自动化启用，安装脚本在生成 `agent-base.toml` 后追加上述两段即可，例如：

```sh
cat >> agent-base.toml <<'EOF'

[oss]
endpoint = "https://codeagentcli.rnd.huawei.com/codeAgentPro"
client_id = "com.huawei.devmind.codebot.apibot"
scope = "1000"
scope_resource = "devuc"

[ldap]
backend = "auto"
host = "china.huawei.com"
base_dn = "DC=china,DC=huawei,DC=com"
EOF
```

追加后运行 `.venv/bin/agent-base doctor` 确认配置解析通过，再启动 `.venv/bin/agent-base serve`。本地无内网环境联调时，把 `[oss]` 指向 mock：

```sh
.venv/bin/agent-base oss-mock --port 8890   # 起本地模拟 OSS（授权页 + getToken + getUserDetail）
# agent-base.toml 里把 [oss].endpoint 指向 http://127.0.0.1:8890，authorize_url 指向 http://127.0.0.1:8890/ssoproxysvr/oauth2/authorize
```

## 5. 登录后的部门映射（说明）

OSS 登录取到部门后，`login_with_identity` 会把部门落库到用户，并按 `SSO 部门映射` 授予对应业务角色；未命中回落默认 `viewer`。管理员在「管理员赋权 → SSO 部门映射」里可：

- 列出已有部门、也可输入新部门；
- 对已有部门新增映射后，立即刷新该部门成员的映射权限；
- 在「成员授权」页查看成员部门、点「刷新部门」重新查询并同步映射角色。
