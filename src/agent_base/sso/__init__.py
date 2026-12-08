"""企业 SSO / OSS 代理登录边界。

本目录是内外网差异的唯一收口：真实内网 OSS 代理（client_code 轮询）、演示 mock、
浏览器登录流程和 ``[oss]`` 配置解析都放在这里。同步内外网代码时保持本目录不覆盖，
其他目录只依赖本目录导出的稳定接口。
"""
from __future__ import annotations

from .browser_login import (LoginStore, MemoryLoginStore, OssProxyLoginManager,
                            SqliteLoginStore, derive_urls)
from .config import parse_oss, parse_ldap
from .ldap_directory import (AdLdapDirectory, EmployeeInfo, IdentityEnricher,
                             LdapDirectory, MockLdapDirectory, account_to_employee_id)

__all__ = ["OssProxyLoginManager", "parse_oss", "parse_ldap", "derive_urls",
           "LoginStore", "MemoryLoginStore", "SqliteLoginStore",
           "EmployeeInfo", "LdapDirectory", "AdLdapDirectory", "MockLdapDirectory",
           "IdentityEnricher", "account_to_employee_id"]
