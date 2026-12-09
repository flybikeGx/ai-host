"""企业 SSO / OSS 代理登录边界。

本目录是内外网差异的唯一收口：真实内网 OSS 代理（client_code 轮询）、演示 mock、
浏览器登录流程、``[oss]``/``[ldap]`` 配置解析，以及员工目录查询（ADO / LDAP / Mock）
都放在这里。同步内外网代码时保持本目录不覆盖，其他目录只依赖本目录导出的稳定接口。
"""
from __future__ import annotations

from .browser_login import (LoginStore, MemoryLoginStore, OssProxyLoginManager,
                            SqliteLoginStore, derive_urls)
from .config import parse_oss, parse_ldap
from .directory import (AdLdapDirectory, AdoDirectory, EmployeeDirectory,
                        EmployeeInfo, IdentityEnricher, MockDirectory,
                        account_to_employee_id, select_directory)

__all__ = ["OssProxyLoginManager", "parse_oss", "parse_ldap", "derive_urls",
           "LoginStore", "MemoryLoginStore", "SqliteLoginStore",
           "EmployeeInfo", "EmployeeDirectory", "MockDirectory", "AdLdapDirectory",
           "AdoDirectory", "select_directory", "IdentityEnricher",
           "account_to_employee_id"]
