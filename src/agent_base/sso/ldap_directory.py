"""企业 AD 目录查询（LDAP）—— OSS 登录后的部门/姓名补充。

背景：内网 ``getUserDetail`` 只回工号（``w3account``），``department``/``name`` 常为空。
本模块用 LDAP 匿名查企业 AD 目录（明文 389），从域账号或工号取回
``displayName``（姓名）、``sn``（工号）、``department``（部门）。

账号口径（2026-12 用户确认）：
- 域账号 ``sAMAccountName`` = 首字母 + 8 位数字（如 ``t00123123``）；
- 工号 ``sn`` = 8 位数字（如 ``00123123``），不足 8 位左侧补 0；
- 域账号去掉首字母即工号。

结构：一个数据类 + 一个目录接口（连接 / 域账号查询 / 工号查询 / 关闭）。
目前只需要两种查询；接口留好扩展点，后续可加「按姓名/联系方式」等查询。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class EmployeeInfo:
    """AD 目录单条员工记录（只取需要的三个属性）。"""
    display_name: str   # displayName — 姓名
    employee_id: str    # sn — 工号（8 位数字）
    department: str     # department — 部门


class LdapDirectory(Protocol):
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


class AdLdapDirectory:
    """真实实现：``ldap3`` 匿名绑定，明文/SSL 可选。``ldap3`` 在 ``connect`` 时才导入。"""

    ATTRS = ("displayName", "sn", "department")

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
                department=_first(attrs.get("department")),
            )
        return None

    def close(self) -> None:
        if self._conn is not None:
            self._conn.unbind()
            self._conn = None


def _first(value) -> str:
    if isinstance(value, (list, tuple)):
        return str(value[0]) if value else ""
    return str(value or "")


# 演示目录：域账号 → 记录。按「域账号 = 首字母 + 工号」造数，两条过滤都能命中。
DEFAULT_DIRECTORY = {
    "t00123123": {"display_name": "王伟", "employee_id": "00123123", "department": "平台部"},
    "t00456002": {"display_name": "李娜", "employee_id": "00456002", "department": "研发部"},
    "t12345678": {"display_name": "赵强", "employee_id": "12345678", "department": "安全部"},
}


class MockLdapDirectory:
    """开发/测试用内存目录，实现同一接口，不触网、不承载真实凭据。"""

    def __init__(self, directory: dict | None = None):
        self._directory = {k: dict(v) for k, v in (directory or DEFAULT_DIRECTORY).items()}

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


class IdentityEnricher:
    """OSS 身份 → 部门/姓名补充：域账号主查，工号兜底；查不到返回空，不抛错。"""

    def __init__(self, directory: LdapDirectory):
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
