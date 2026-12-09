"""企业员工目录查询抽象：按环境自动选择 ADO / LDAP(ldap3) / Mock 三种后端。

背景：OSS 登录后 ``getUserDetail`` 只回工号（``w3account``，即域账号），
``department``/``name`` 常为空。本模块从企业 AD 目录按域账号或工号取回
``displayName``（姓名）、``sn``（工号）、``department``（部门）。

后端选择（``select_directory``）：
- Windows（``os.name == "nt"``）且 pywin32 可用 → ADO（``ADsDSOObject`` 走
  Windows 集成认证，无需账号密码）；
- 配置了 ``[ldap].host`` → 标准 LDAP（``ldap3``，纯 Python，跨平台，mac 可跑）；
- 都不满足 → ``None``（不启用补全；开发/测试用 ``MockDirectory`` 显式构造）。

账号口径（2026-12 用户确认）：
- 域账号 ``sAMAccountName`` = 首字母 + 8 位数字（如 ``t00123123``）；
- 工号 ``sn`` = 8 位数字（如 ``00123123``），不足 8 位左侧补 0；
- 域账号去掉首字母即工号。

结构：一个数据类 + 一个目录接口（连接 / 域账号查询 / 工号查询 / 关闭）。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class EmployeeInfo:
    """AD 目录单条员工记录（只取需要的三个属性）。"""
    display_name: str   # displayName — 姓名
    employee_id: str    # sn — 工号（8 位数字）
    department: str     # department — 部门


class EmployeeDirectory(Protocol):
    """目录查询接口：连接 / 域账号查询 / 工号查询 / 关闭。"""

    def connect(self) -> None: ...

    def lookup_by_account(self, sam_account_name: str) -> EmployeeInfo | None: ...

    def lookup_by_employee_id(self, employee_id: str) -> EmployeeInfo | None: ...

    def close(self) -> None: ...


def account_to_employee_id(account: str) -> str:
    """域账号（首字母 + 8 位数字）→ 工号（8 位数字，不足左补 0）。

    规则：去掉首字母；剩下若不是 8 位数字，左侧补 0。非字母开头的输入按工号
    直接处理（宽容处理，方便复用）。
    """
    value = (account or "").strip()
    if not value:
        return ""
    body = value[1:] if value[0].isalpha() else value
    digits = "".join(ch for ch in body if ch.isdigit())
    return digits.zfill(8) if digits else ""


# LDAP 过滤值转义（RFC 4515）：域账号格式本已受限，仍做防御，避免特殊字符破坏过滤。
_LDAP_ESCAPE = str.maketrans({
    "\\": "\\5c",
    "*": "\\2a",
    "(": "\\28",
    ")": "\\29",
    "\x00": "\\00",
})


def escape_filter(value: str) -> str:
    return str(value or "").translate(_LDAP_ESCAPE)


def _first(value) -> str:
    if isinstance(value, (list, tuple)):
        return str(value[0]) if value else ""
    return str(value or "")


# AD 目录里「部门」的属性名（不是 department，内网实测用 physicalDeliveryOfficeName）。
DEPT_ATTR = "physicalDeliveryOfficeName"


def _pywin32_available() -> bool:
    """仅 Windows 且 pywin32 可导入时返回 True；mac/Linux 恒为 False。"""
    if os.name != "nt":
        return False
    try:
        import win32com.client  # noqa: F401
        return True
    except ImportError:
        return False


# 演示目录：域账号 → 记录。按「域账号 = 首字母 + 工号」造数，两条过滤都能命中。
DEFAULT_DIRECTORY = {
    "t00123123": {"display_name": "王伟", "employee_id": "00123123", "department": "平台部"},
    "t00456002": {"display_name": "李娜", "employee_id": "00456002", "department": "研发部"},
    "t12345678": {"display_name": "赵强", "employee_id": "12345678", "department": "安全部"},
}


class MockDirectory:
    """开发/测试用内存目录，实现同一接口，不触网、不承载真实凭据。

    ``MockDirectory()`` 使用演示目录（``DEFAULT_DIRECTORY``）；显式传 ``{}`` 得到
    空目录（生产回落用，避免注入假数据）。
    """

    def __init__(self, directory: dict | None = None):
        source = DEFAULT_DIRECTORY if directory is None else directory
        self._directory = {k: dict(v) for k, v in source.items()}

    def connect(self) -> None:
        return None

    def lookup_by_account(self, sam_account_name: str) -> EmployeeInfo | None:
        entry = self._directory.get((sam_account_name or "").strip())
        return EmployeeInfo(**entry) if entry else None

    def lookup_by_employee_id(self, employee_id: str) -> EmployeeInfo | None:
        target = (employee_id or "").strip()
        for entry in self._directory.values():
            if entry.get("employee_id") == target:
                return EmployeeInfo(**entry)
        return None

    def close(self) -> None:
        return None


class AdLdapDirectory:
    """跨平台真实后端：``ldap3`` 匿名绑定，明文/SSL 可选。``ldap3`` 在 ``connect`` 时才导入。"""

    ATTRS = ("displayName", "sn", DEPT_ATTR)

    def __init__(self, host: str, base_dn: str, *, port: int = 389,
                 use_ssl: bool = False, timeout: float = 10.0):
        self.host = host
        self.base_dn = base_dn
        self.port = port
        self.use_ssl = use_ssl
        self.timeout = timeout
        self._conn = None

    def connect(self) -> None:
        import ldap3  # 延迟导入，mock/单元测试路径不依赖 ldap3

        self._server = ldap3.Server(self.host, port=self.port, use_ssl=self.use_ssl,
                                    connect_timeout=self.timeout)
        self._conn = ldap3.Connection(self._server, auto_bind=True)  # 匿名绑定

    def lookup_by_account(self, sam_account_name: str) -> EmployeeInfo | None:
        return self._search(
            f"(&(objectClass=user)(sAMAccountName={escape_filter(sam_account_name)}))")

    def lookup_by_employee_id(self, employee_id: str) -> EmployeeInfo | None:
        return self._search(
            f"(&(objectClass=user)(sn={escape_filter(employee_id)}))")

    def _search(self, filter_str: str) -> EmployeeInfo | None:
        if self._conn is None:
            raise RuntimeError("LDAP 尚未连接")
        if not self._conn.search(self.base_dn, filter_str, attributes=list(self.ATTRS)):
            return None
        for entry in self._conn.entries:
            attrs = entry.entry_attributes_as_dict
            return EmployeeInfo(
                display_name=_first(attrs.get("displayName")),
                employee_id=_first(attrs.get("sn")),
                department=_first(attrs.get(DEPT_ATTR)),
            )
        return None

    def close(self) -> None:
        if self._conn is not None:
            self._conn.unbind()
            self._conn = None


class AdoDirectory:
    """Windows 专用：ADO（``ADsDSOObject``）走 Windows 集成认证，无需账号密码。

    只在 ``os.name == "nt"`` 且 pywin32 可用时由 ``select_directory`` 构造；
    pywin32 在 ``connect()`` 里延迟导入，mac/CI 不依赖。本实现**只写、不在 mac
    上测试**，验证交给内网 Windows 的探路脚本（``scripts/ado_probe/probe_ado.py``）。
    """

    ATTRS = ("displayName", "sn", DEPT_ATTR)

    def __init__(self, host: str = "", base_dn: str = ""):
        if os.name != "nt":  # 防护：非 Windows 不得构造 ADO 后端
            raise RuntimeError("AdoDirectory 仅在 Windows 上可用（需要 pywin32 + ADO）")
        self.host = host
        self.base_dn = base_dn
        self._conn = None

    def _ldap_url(self) -> str:
        # LDAP://china.huawei.com/DC=china,DC=huawei,DC=com
        base = f"{self.host}/{self.base_dn}" if self.host else self.base_dn
        return f"LDAP://{base}" if base else ""

    def connect(self) -> None:
        import win32com.client  # 延迟导入：仅 Windows + pywin32

        conn = win32com.client.Dispatch("ADODB.Connection")
        conn.Provider = "ADsDSOObject"
        conn.Open()  # 走当前 Windows 用户集成认证（SSPI/Kerberos），无账号密码
        self._conn = conn

    def lookup_by_account(self, sam_account_name: str) -> EmployeeInfo | None:
        return self._search(
            f"(&(objectClass=user)(sAMAccountName={escape_filter(sam_account_name)}))")

    def lookup_by_employee_id(self, employee_id: str) -> EmployeeInfo | None:
        return self._search(
            f"(&(objectClass=user)(sn={escape_filter(employee_id)}))")

    def _search(self, filter_str: str) -> EmployeeInfo | None:
        if self._conn is None:
            raise RuntimeError("ADO 尚未连接")
        import win32com.client

        cmd = win32com.client.Dispatch("ADODB.Command")
        cmd.ActiveConnection = self._conn
        cmd.Properties["Page Size"] = 1000
        cmd.CommandText = (
            f"<{self._ldap_url()}>;{filter_str};{','.join(self.ATTRS)};subtree")
        rs, _ = cmd.Execute()
        try:
            if rs.EOF:
                return None
            fields = rs.Fields
            return EmployeeInfo(
                display_name=_first(fields("displayName").Value),
                employee_id=_first(fields("sn").Value),
                department=_first(fields(DEPT_ATTR).Value),
            )
        finally:
            rs.Close()

    def close(self) -> None:
        if self._conn is not None:
            self._conn.Close()
            self._conn = None


def select_directory(ldap_config: dict | None = None) -> EmployeeDirectory:
    """按 ``backend`` 开关与环境选择目录后端。

    ``backend``：``auto``（默认）/ ``ado`` / ``ldap`` / ``mock``。

    - ``ado``：Windows 且 pywin32 可用、且配了 host 才选 ADO（host 为空不选 ADO）；
    - ``ldap``：配了 host 才选 ldap3；
    - ``mock``：显式空目录；
    - ``auto``：Windows + pywin32 + host → ADO；配 host → ldap3；否则空 Mock。
    """
    ldap = ldap_config or {}
    backend = ldap.get("backend", "auto")
    host = (ldap.get("host") or "").strip()
    base_dn = (ldap.get("base_dn") or "").strip()
    port = ldap.get("port", 389)
    use_ssl = ldap.get("use_ssl", False)

    def _ado_ok() -> bool:
        # host 为空不选 ADO；非 Windows 由 AdoDirectory 构造防护兜底。
        return bool(host) and os.name == "nt" and _pywin32_available()

    if backend == "ado":
        return AdoDirectory(host, base_dn) if _ado_ok() else MockDirectory({})
    if backend == "ldap":
        return (AdLdapDirectory(host, base_dn, port=port, use_ssl=use_ssl)
                if host else MockDirectory({}))
    if backend == "mock":
        return MockDirectory({})
    # auto
    if _ado_ok():
        return AdoDirectory(host, base_dn)
    if host:
        return AdLdapDirectory(host, base_dn, port=port, use_ssl=use_ssl)
    return MockDirectory({})


class IdentityEnricher:
    """OSS 身份 → 部门/姓名补充：域账号主查，工号兜底；查不到返回空，不抛错。"""

    def __init__(self, directory: EmployeeDirectory):
        self.directory = directory

    def enrich(self, identity: dict) -> dict:
        account = (identity.get("w3account") or "").strip()
        if not account:
            return {}
        self.directory.connect()
        try:
            emp = self.directory.lookup_by_account(account)
            if emp is None:
                employee_id = account_to_employee_id(account)
                if employee_id:
                    emp = self.directory.lookup_by_employee_id(employee_id)
        finally:
            self.directory.close()
        if emp is None:
            return {}
        return {"name": emp.display_name, "department": emp.department,
                "employee_id": emp.employee_id}
