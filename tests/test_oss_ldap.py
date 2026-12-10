"""LDAP 目录查询 + OSS 登录后部门/姓名补全（端到端）。

覆盖：域账号/工号归一化、mock 目录两种查询、补全器（域账号主查 + 工号兜底）、
``[ldap]`` 配置解析，以及 ``OssProxyLoginManager.exchange`` 在 getUserDetail 缺
部门/姓名时用 AD 目录补全（含真实 HTTP mock 与 live uvicorn mock 两条链路）。
"""
from __future__ import annotations

import json

import httpx
import pytest

from agent_base.sso import (IdentityEnricher, MockDirectory, account_to_employee_id,
                            parse_ldap, select_directory)
from agent_base.sso.browser_login import MemoryLoginStore, OssProxyLoginManager
from agent_base.sso.config import DEFAULT_CLIENT_ID
from agent_base.sso.mock_oss import create_app

CALLBACK = "http://testserver/codeAgentPro/oauth/callback"


def _manager(endpoint, *, store=None, http_transport=None, enricher=None) -> OssProxyLoginManager:
    return OssProxyLoginManager(
        authorize_url=f"{endpoint}/ssoproxysvr/oauth2/authorize", client_id=DEFAULT_CLIENT_ID,
        scope="1000", scope_resource="devuc",
        callback_url=f"{endpoint}/codeAgentPro/oauth/callback",
        get_token_url=f"{endpoint}/codeAgentPro/oauth/getToken",
        get_user_detail_url=f"{endpoint}/codeAgentPro/auth/internal/getUserDetail",
        store=store, http_transport=http_transport, enricher=enricher)


# ---- 归一化 ---------------------------------------------------------------

@pytest.mark.parametrize("account, expected", [
    ("t00123123", "00123123"),     # 首字母 + 8 位数字
    ("t123", "00000123"),          # 不足 8 位左补 0
    ("t12345678", "12345678"),
    ("00123123", "00123123"),      # 已经是纯数字工号
    ("", ""),
])
def test_account_to_employee_id(account, expected):
    assert account_to_employee_id(account) == expected


def test_escape_filter_neutralizes_ldap_specials():
    from agent_base.sso.directory import escape_filter
    assert escape_filter("a*b(c)") == r"a\2ab\28c\29"
    assert escape_filter("t00123123") == "t00123123"


# ---- mock 目录与补全器 -----------------------------------------------------

def test_mock_directory_lookup_by_account_and_employee_id():
    directory = MockDirectory()
    emp = directory.lookup_by_account("t00123123")
    assert emp is not None
    assert (emp.display_name, emp.employee_id, emp.department) == ("王伟", "00123123", "平台部")
    assert directory.lookup_by_account("t99999999") is None
    # 工号也能命中同一条
    assert directory.lookup_by_employee_id("00123123") == emp


def test_enricher_account_primary_and_employee_id_fallback():
    enricher = IdentityEnricher(MockDirectory())
    # 域账号主查命中
    out = enricher.enrich({"w3account": "t00123123"})
    assert out == {"name": "王伟", "department": "平台部", "employee_id": "00123123"}
    # 工号兜底命中（域账号查不到时用去首字母的工号）
    out = enricher.enrich({"w3account": "t00456002"})
    assert out["department"] == "研发部" and out["name"] == "李娜"
    # 查不到返回空、不抛错
    assert enricher.enrich({"w3account": "t99999999"}) == {}
    assert enricher.enrich({}) == {}
    assert enricher.enrich({"w3account": ""}) == {}


# ---- 配置解析 -------------------------------------------------------------

def test_parse_ldap_empty_disables():
    assert parse_ldap({}) == {}


def test_parse_ldap_host_and_base_dn_with_defaults():
    assert parse_ldap({"host": "china.huawei.com", "base_dn": "DC=china,DC=huawei,DC=com"}) == {
        "backend": "auto", "host": "china.huawei.com",
        "base_dn": "DC=china,DC=huawei,DC=com", "port": 389, "use_ssl": False}


def test_parse_ldap_backend_switch():
    # 显式 mock 无需 host
    assert parse_ldap({"backend": "mock"}) == {"backend": "mock"}
    # 显式 ado/ldap 必须有 host
    with pytest.raises(ValueError, match="host"):
        parse_ldap({"backend": "ado"})
    with pytest.raises(ValueError, match="host"):
        parse_ldap({"backend": "ldap"})
    # 非法 backend
    with pytest.raises(ValueError, match="backend"):
        parse_ldap({"host": "h", "base_dn": "dc", "backend": "nope"})


def test_parse_ldap_requires_base_dn():
    with pytest.raises(ValueError, match="base_dn"):
        parse_ldap({"host": "china.huawei.com"})


def test_parse_ldap_rejects_unknown_and_bad_port():
    with pytest.raises(ValueError, match="不支持的字段"):
        parse_ldap({"host": "h", "base_dn": "dc", "extra": 1})
    with pytest.raises(ValueError, match="port"):
        parse_ldap({"host": "h", "base_dn": "dc", "port": 0})


# ---- exchange 不查询目录；首次建号才补全 -----------------------------------

def _oss_http_handler(detail: dict):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth/getToken"):
            return httpx.Response(200, json={"access_token": "tok-1"})
        if request.url.path.endswith("/auth/internal/getUserDetail"):
            return httpx.Response(200, json={"data": detail})
        return httpx.Response(404)
    return handler


def test_exchange_returns_raw_user_detail_without_directory_query():
    """exchange 不再每次登录查目录，只返回 getUserDetail 原值（部门/姓名留空）。"""
    manager = _manager(
        "http://127.0.0.1:9",
        store=MemoryLoginStore(),
        http_transport=httpx.MockTransport(
            _oss_http_handler({"w3account": "t00123123"})),   # 缺 department/name
        enricher=IdentityEnricher(MockDirectory()))
    started = manager.start()
    identity = manager.exchange(started["client_code"])
    assert identity["w3account"] == "t00123123"
    assert identity.get("department") == ""   # 未补全（目录补全移到首次建号）
    assert identity.get("name") == ""


def test_login_with_identity_enriches_on_first_login_only(config):
    """目录补全只在首次建号发生；二次登录不重复查询、不重算映射。"""
    from agent_base.governance.service import Governance

    gov = Governance(config)
    gov.bootstrap(admin_password="pw")

    class CountingDirectory(MockDirectory):
        def __init__(self):
            super().__init__()
            self.calls = 0
        def lookup_by_account(self, account):
            self.calls += 1
            return super().lookup_by_account(account)

    directory = CountingDirectory()
    enricher = IdentityEnricher(directory)
    first = gov.login_with_identity(
        {"w3account": "t00123123", "department": "", "name": ""}, enricher=enricher)["user"]
    assert first["department"] == "平台部"
    assert first["display_name"] == "王伟"
    assert directory.calls == 1
    # 二次登录：不查目录、不重算，部门与显示名保持原值。
    second = gov.login_with_identity(
        {"w3account": "t00123123", "department": "", "name": ""}, enricher=enricher)["user"]
    assert second["department"] == "平台部"
    assert second["display_name"] == "王伟"
    assert directory.calls == 1  # 未新增查询


# ---- 端到端：live uvicorn mock OSS client_code 轮询 -------------------------

def test_full_flow_against_live_mock_with_ldap_enrich():
    import socket
    import threading
    import time

    import uvicorn

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    endpoint = f"http://127.0.0.1:{port}"

    # getUserDetail 只回 w3account，department/name 留空。
    app = create_app(directory={
        "t00123123": {"password": "demo-pass-1", "department": "", "name": "", "region": "y"},
    })
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.05)
    assert server.started
    try:
        manager = _manager(endpoint, store=MemoryLoginStore(),
                           enricher=IdentityEnricher(MockDirectory()))
        started = manager.start()

        with httpx.Client(follow_redirects=False, timeout=10) as client:
            page = client.get(started["authorize_url"])
            import re
            match = re.search(r'name="login_id" value="([^"]+)"', page.text)
            submitted = client.post(f"{endpoint}/ssoproxysvr/oauth2/authorize",
                                    data={"login_id": match.group(1), "account": "t00123123",
                                          "password": "demo-pass-1"})
            assert submitted.status_code == 302

        identity = manager.exchange(started["client_code"])
        assert identity["w3account"] == "t00123123"
        assert identity.get("department") == ""   # exchange 不再查目录（首次建号才补全）
    finally:
        server.should_exit = True
        thread.join(timeout=5)


# ---- 治理层：补全后的部门/姓名落到账号 -------------------------------------

def test_login_with_identity_uses_enriched_department_and_name(config):
    from agent_base.governance.service import Governance

    gov = Governance(config)
    session = gov.login_with_identity({
        "w3account": "t00123123", "department": "平台部/基础设施",
        "name": "王伟", "region": "y"})
    assert session["user"]["huawei_w3account"] == "t00123123"
    assert session["user"]["display_name"] == "王伟"


# ---- 后端选择与 ADO 防护（ADO 本身只写不测，这里只验证选择逻辑与防护）-------

def test_select_directory_picks_ldap_when_configured():
    """配了 [ldap].host → 标准 LDAP(ldap3)；非 Windows 上永不选 ADO。"""
    from agent_base.sso import AdLdapDirectory

    directory = select_directory({"host": "china.huawei.com",
                                  "base_dn": "DC=china,DC=huawei,DC=com"})
    assert isinstance(directory, AdLdapDirectory)


def test_select_directory_falls_back_to_empty_mock():
    """无 [ldap].host 且非 Windows → 回落空 Mock（无假数据，补全退化为无操作）。"""
    directory = select_directory({})
    assert isinstance(directory, MockDirectory)
    assert directory.lookup_by_account("t00123123") is None
    assert directory.lookup_by_employee_id("00123123") is None
    assert select_directory(None) is not None


def test_select_directory_backend_switch():
    """backend 显式开关：mock/ldap 直接命中；ado 在非 Windows（或 host 为空）回落 Mock。"""
    from agent_base.sso import AdLdapDirectory

    assert isinstance(select_directory({"backend": "mock"}), MockDirectory)
    assert isinstance(select_directory({"backend": "ldap", "host": "h", "base_dn": "dc"}),
                      AdLdapDirectory)
    # ado：非 Windows 上不选 ADO（构造会走防护），安全回落空 Mock
    assert isinstance(select_directory({"backend": "ado", "host": "h", "base_dn": "dc"}),
                      MockDirectory)
    assert isinstance(select_directory({"backend": "ado"}), MockDirectory)  # host 为空不选 ADO


def test_ado_directory_guarded_on_non_windows():
    """防护：非 Windows 上构造 ADO 后端直接报错，不进 mac 的 CI。"""
    import os
    from agent_base.sso import AdoDirectory

    if os.name == "nt":  # pragma: no cover - 本机就是 Windows 时跳过
        pytest.skip("ADO 探路请在内网 Windows 上运行 scripts/ado_probe/probe_ado.py")
    with pytest.raises(RuntimeError, match="仅.*Windows"):
        AdoDirectory("china.huawei.com", "DC=china,DC=huawei,DC=com")
