"""企业 SSO / OIDC 登录边界。

本目录是内外网差异的唯一收口：真实内网 OIDC、演示 mock、浏览器登录流程和
``[oss]`` 配置解析都放在这里。同步内外网代码时保持本目录不覆盖，其他目录
只依赖本目录导出的稳定接口。
"""
from __future__ import annotations

from .browser_login import BrowserLoginManager
from .config import parse_oss

__all__ = ["BrowserLoginManager", "parse_oss"]
