# ADO 目录探路脚本（内网 Windows 适配指南）

本目录是 ADO 后端的**探路脚本**，给内网 AI / 内网开发者快速验证并适配
`AdoDirectory`（Windows 集成认证查企业 AD）用。生产代码在
`src/agent_base/sso/directory.py` 的 `AdoDirectory`，这里只负责在真实内网 Windows
机器上把那条链路跑通一次。

## 1. 目的

OSS 登录后 `getUserDetail` 只回工号（`w3account`，即域账号），部门/姓名常为空。
`AdoDirectory` 用 **ADO（ADsDSOObject）走当前 Windows 用户的集成认证**（SSPI/Kerberos），
**不需要账号密码**，从 AD 取回：

- `displayName` —— 姓名
- `sn` —— 工号（8 位数字）
- `physicalDeliveryOfficeName` —— 部门

## 2. 前置条件

- 内网 Windows 机器（已加域，能解析 `china.huawei.com` 且当前登录用户有 AD 读权限）
- Python 3.11+
- `pip install pywin32`（仅 ADO 后端需要；mac/Linux 走 LDAP/ldap3，不装这个）

## 3. 运行

```powershell
python probe_ado.py --host china.huawei.com --base-dn "DC=china,DC=huawei,DC=com" --account t00123123
```

预期输出（三个字段都取到即成功）：

```
RESULT: EmployeeInfo(display_name='王伟', employee_id='00123123', department='平台部')
```

- 退出码 `0`：查询成功；
- 退出码 `2`：连上但查不到该账号（检查账号 / 域是否一致）；
- 抛异常：连接失败（检查网络、域、`--base-dn` 拼写）。

## 4. 快速适配清单

探路脚本只是把同一段逻辑独立跑一次；确认字段口径后，生产 `AdoDirectory` 通常无需改动。
若内网 AD 与预期有差异，按下面顺序核对：

1. **LDAP URL**：`AdoDirectory._ldap_url()` 目前拼成
   `LDAP://{host}/{base_dn}`，如 `LDAP://china.huawei.com/DC=china,DC=huawei,DC=com`。
   若内网走 `GC://`（全局目录）或不同主机，改这里。
2. **过滤**：域账号 `(&(objectClass=user)(sAMAccountName={账号}))`；
   工号 `(&(objectClass=user)(sn={工号}))`。若 `sn` 不是工号（例如工号在别的属性），
   改 `lookup_by_account` / `lookup_by_employee_id` 里的属性名。
3. **返回字段**：`AdoDirectory.ATTRS = ("displayName", "sn", "physicalDeliveryOfficeName")`
   与 `_search` 里的取值一一对应（部门属性是 `physicalDeliveryOfficeName`，不是
   `department`）。若内网属性名有差异，改 `ATTRS` 与取值。
4. **认证**：`connect()` 里 `conn.Open()` 不带凭据即走集成认证。若内网要求显式绑定
   （极少见），改 `connect()` 的 connection string；正常无需改。
5. **分页**：`cmd.Properties["Page Size"] = 1000`，单条查询无需调。

## 5. 与生产代码的关系

- 生产入口：`src/agent_base/sso/directory.py` 的 `select_directory()`——
  Windows + pywin32 → `AdoDirectory`；配了 `[ldap].host` → `AdLdapDirectory`（ldap3）；
  否则不启用。
- 探路脚本不在 mac 的 CI 里跑（`sys.platform != "win32"` 直接退出），`AdoDirectory`
  构造也带 `os.name != "nt"` 防护，mac 上不会误触发。
- 适配完成后，把差异回填到 `AdoDirectory` 并在此 README 记一行「内网实测」即可。
