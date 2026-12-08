"""OSS 代理 + client_code 轮询流程与约束验证。

覆盖：模拟代理端点（authorize/callback/getToken/getUserDetail）、完整 client_code
轮询、授权前 pending、未知 client_code 报错、SQLite store 跨实例恢复。
"""
from __future__ import annotations

import json
import re
import socket
import ssl
import threading
import time
import urllib.parse
from pathlib import Path

import certifi
import httpx
import pytest
from fastapi.testclient import TestClient

from agent_base.sso.browser_login import (MemoryLoginStore, OssProxyLoginManager,
                                          SqliteLoginStore, derive_urls)
from agent_base.sso.config import (DEFAULT_AUTHORIZE_URL, DEFAULT_CLIENT_ID,
                                   normalize_endpoint)
from agent_base.sso.mock_oss import create_app

CALLBACK = "http://testserver/codeAgentPro/oauth/callback"


def _manager(endpoint: str, *, store=None, http_transport=None) -> OssProxyLoginManager:
    return OssProxyLoginManager(
        authorize_url=f"{endpoint}/ssoproxysvr/oauth2/authorize", client_id=DEFAULT_CLIENT_ID,
        scope="1000", scope_resource="devuc",
        callback_url=f"{endpoint}/codeAgentPro/oauth/callback",
        get_token_url=f"{endpoint}/codeAgentPro/oauth/getToken",
        get_user_detail_url=f"{endpoint}/codeAgentPro/auth/internal/getUserDetail",
        store=store, http_transport=http_transport)


def test_from_oss_derives_codeagent_urls():
    """Web 应用从 [oss] 配置建 manager 时，按代理基址派生固定路径（生产契约）。"""
    oss = {"endpoint": "https://codeagentcli.rnd.huawei.com/codAgentPro",
           "authorize_url": "https://ssoproxysvr.example.com/ssoproxysvr/oauth2/authorize",
           "client_id": DEFAULT_CLIENT_ID, "scope": "1000", "scope_resource": "devuc"}
    manager = OssProxyLoginManager.from_oss(oss)
    assert derive_urls(oss["endpoint"]) == (
        "https://codeagentcli.rnd.huawei.com/codeAgentPro/oauth/callback",
        "https://codeagentcli.rnd.huawei.com/codeAgentPro/oauth/getToken",
        "https://codeagentcli.rnd.huawei.com/codeAgentPro/auth/internal/getUserDetail")
    assert manager.callback_url.endswith("/codeAgentPro/oauth/callback")
    assert manager.get_token_url.endswith("/codeAgentPro/oauth/getToken")
    assert manager.get_user_detail_url.endswith("/codeAgentPro/auth/internal/getUserDetail")
    assert manager.authorize_url == "https://ssoproxysvr.example.com/ssoproxysvr/oauth2/authorize"


def test_from_oss_endpoint_only_uses_intranet_defaults():
    """只配 endpoint 也能建 manager：授权页/client_id 用内网默认值。"""
    manager = OssProxyLoginManager.from_oss({"endpoint": "https://codeagentcli.example.com"})
    assert manager.callback_url == "https://codeagentcli.example.com/codeAgentPro/oauth/callback"
    assert manager.authorize_url == DEFAULT_AUTHORIZE_URL
    assert manager.client_id == DEFAULT_CLIENT_ID


def _authorize(client: TestClient, client_code: str = "clientcode-123"):
    redirect_uri = f"{CALLBACK}?client_code={client_code}"
    page = client.get("/ssoproxysvr/oauth2/authorize", params={
        "client_id": DEFAULT_CLIENT_ID, "redirect_uri": redirect_uri, "scope": "1000",
        "response_type": "code", "scope_resource": "devuc"})
    match = re.search(r'name="login_id" value="([^"]+)"', page.text)
    assert match, "授权页缺少 login_id 隐藏字段"
    submitted = client.post("/ssoproxysvr/oauth2/authorize",
                            data={"login_id": match.group(1), "account": "w000001",
                                  "password": "demo-pass-1"}, follow_redirects=False)
    assert submitted.status_code == 302, submitted.text
    assert submitted.headers["location"] == redirect_uri


def test_mock_proxy_endpoints():
    app = create_app()
    client = TestClient(app)
    _authorize(client)

    assert client.get("/codeAgentPro/oauth/callback?client_code=clientcode-123").status_code == 200
    # 真实契约：getToken 是 POST JSON（clientCode + redirectUrl）；未授权返回
    # 200 + access_token=null，而不是 404。
    pending = client.post("/codeAgentPro/oauth/getToken",
                          json={"clientCode": "unknown",
                                "redirectUrl": f"{CALLBACK}?client_code=unknown"})
    assert pending.status_code == 200 and pending.json()["access_token"] is None
    token = client.post("/codeAgentPro/oauth/getToken", json={
        "clientCode": "clientcode-123",
        "redirectUrl": f"{CALLBACK}?client_code=clientcode-123",
    }).json()["access_token"]
    assert token
    # redirectUrl 必须与授权时使用的回跳地址完全一致。
    mismatch = client.post("/codeAgentPro/oauth/getToken", json={
        "clientCode": "clientcode-123",
        "redirectUrl": f"{CALLBACK}?client_code=other",
    })
    assert mismatch.status_code == 400
    detail = client.post("/codeAgentPro/auth/internal/getUserDetail",
                         headers={"X-Auth-Token": token}).json()["data"]
    assert detail["w3account"] == "w000001"
    assert detail["department"] == "平台部"
    assert detail["name"] == "王伟"
    assert detail["region"] == "y"


@pytest.mark.parametrize("endpoint, expected", [
    ("https://host", "https://host/codeAgentPro"),
    ("https://host/", "https://host/codeAgentPro"),
    ("https://host/codeAgentPro", "https://host/codeAgentPro"),
    ("https://host/codAgentPro", "https://host/codeAgentPro"),  # 历史拼写
    ("https://host/proxy", "https://host/proxy/codeAgentPro"),
    ("https://host/proxy/codeAgentPro/", "https://host/proxy/codeAgentPro"),
])
def test_normalize_endpoint(endpoint, expected):
    """endpoint 可只配主机、已带 /codeAgentPro 或写成 codAgentPro，统一归一。"""
    assert normalize_endpoint(endpoint) == expected


def test_request_uses_system_proxy_then_direct_with_enterprise_ca(monkeypatch, tmp_path):
    """非 loopback 先用系统代理；代理失败再直连并带 REQUESTS_CA_BUNDLE/SSL_CERT_FILE。"""
    import httpx

    import agent_base.sso.browser_login as browser_login

    ca = tmp_path / "corp-ca.pem"
    ca.write_text(Path(certifi.where()).read_text(encoding="ascii"), encoding="ascii")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(ca))
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    calls = []

    class FakeClient:
        def __init__(self, **kwargs):
            self.options = kwargs
            calls.append(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def request(self, method, url, **kwargs):
            if self.options.get("trust_env"):
                raise httpx.ProxyError("proxy unreachable")
            return httpx.Response(200, json={"access_token": "token-1"})

    monkeypatch.setattr(browser_login.httpx, "Client", FakeClient)
    manager = _manager("https://codeagent.example.com")
    assert manager._get_token("client-code") == "token-1"
    assert [call["trust_env"] for call in calls] == [True, False]
    # 代理尝试和直连回退都必须使用同一份企业 CA。
    assert all(isinstance(call["verify"], ssl.SSLContext) for call in calls)
    assert calls[0]["verify"] is calls[1]["verify"]


def test_request_loopback_always_direct(monkeypatch):
    """loopback（本地 mock/自检）不经过系统代理，避免 HTTP_PROXY 劫持 127.0.0.1。"""
    import httpx

    import agent_base.sso.browser_login as browser_login

    calls = []

    class FakeClient:
        def __init__(self, **kwargs):
            calls.append(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def request(self, method, url, **kwargs):
            return httpx.Response(200, json={"access_token": "token-2"})

    monkeypatch.setattr(browser_login.httpx, "Client", FakeClient)
    manager = _manager("http://127.0.0.1:9")
    assert manager._get_token("client-code") == "token-2"
    assert [call["trust_env"] for call in calls] == [False]


_PEM_A = "-----BEGIN CERTIFICATE-----\nAAA\n-----END CERTIFICATE-----\n"
_PEM_B = "-----BEGIN CERTIFICATE-----\nBBB\n-----END CERTIFICATE-----\n"


def test_enterprise_ca_env_takes_priority(monkeypatch, tmp_path):
    """环境变量优先：REQUESTS_CA_BUNDLE > SSL_CERT_FILE > 系统证书存储。"""
    import agent_base.sso.browser_login as browser_login

    preferred = tmp_path / "preferred.pem"
    other = tmp_path / "other.pem"
    preferred.write_text(_PEM_A, encoding="ascii")
    other.write_text(_PEM_B, encoding="ascii")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(preferred))
    monkeypatch.setenv("SSL_CERT_FILE", str(other))
    assert browser_login.enterprise_ca_bundle() == str(preferred)

    monkeypatch.delenv("REQUESTS_CA_BUNDLE")
    assert browser_login.enterprise_ca_bundle() == str(other)


def test_enterprise_ca_merges_certifi_and_system_store_and_caches(monkeypatch, tmp_path):
    """未配置环境变量时合并 certifi + 系统证书，并同时命中内存/文件缓存。"""
    import agent_base.sso.browser_login as browser_login

    monkeypatch.delenv("REQUESTS_CA_BUNDLE", raising=False)
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.setattr(browser_login, "_CA_BUNDLE_CACHE", {})
    monkeypatch.setattr(browser_login, "_ca_cache_dir", lambda: tmp_path)
    monkeypatch.setattr(browser_login, "_certifi_pem_blocks", lambda: [_PEM_A])
    monkeypatch.setattr(browser_login, "_platform_pem_blocks", lambda: [_PEM_B])

    path = browser_login.enterprise_ca_bundle()
    assert path and Path(path).is_file()
    content = Path(path).read_text(encoding="ascii")
    assert _PEM_A.strip() in content and _PEM_B.strip() in content

    assert browser_login.enterprise_ca_bundle() == path  # 内存缓存
    mtime = Path(path).stat().st_mtime_ns
    monkeypatch.setattr(browser_login, "_CA_BUNDLE_CACHE", {})
    assert browser_login.enterprise_ca_bundle() == path  # 文件缓存，不重写
    assert Path(path).stat().st_mtime_ns == mtime


def test_platform_pem_blocks_dispatch(monkeypatch):
    """按平台选择 Windows / macOS / Linux 的系统证书导出实现。"""
    import agent_base.sso.browser_login as browser_login

    monkeypatch.setattr(browser_login, "_pem_blocks_from_windows", lambda: ["win"])
    monkeypatch.setattr(browser_login, "_pem_blocks_from_macos", lambda: ["mac"])
    monkeypatch.setattr(browser_login, "_pem_blocks_from_linux", lambda: ["linux"])
    monkeypatch.setattr(browser_login.sys, "platform", "win32")
    assert browser_login._platform_pem_blocks() == ["win"]
    monkeypatch.setattr(browser_login.sys, "platform", "darwin")
    assert browser_login._platform_pem_blocks() == ["mac"]
    monkeypatch.setattr(browser_login.sys, "platform", "linux")
    assert browser_login._platform_pem_blocks() == ["linux"]


def test_windows_pem_blocks_export_root_and_ca_store(monkeypatch):
    """Windows 导出 ROOT/CA 证书存储并把 DER 转 PEM。"""
    import agent_base.sso.browser_login as browser_login

    monkeypatch.setattr(browser_login.ssl, "enum_certificates",
                        lambda store: [(b"der-" + store.encode(), "x509", True)],
                        raising=False)
    monkeypatch.setattr(
        browser_login.ssl, "DER_cert_to_PEM_cert",
        lambda cert: f"-----BEGIN CERTIFICATE-----\n{cert.decode()}\n"
                     f"-----END CERTIFICATE-----\n")
    blocks = browser_login._pem_blocks_from_windows()
    assert len(blocks) == 2
    assert "der-ROOT" in blocks[0] and "der-CA" in blocks[1]


def test_macos_pem_blocks_use_security(monkeypatch):
    """macOS 通过 security 命令导出钥匙串证书。"""
    import agent_base.sso.browser_login as browser_login

    class Result:
        returncode = 0
        stdout = _PEM_A

    monkeypatch.setattr(browser_login.subprocess, "run", lambda *args, **kwargs: Result())
    assert any(_PEM_A.strip() in block for block in browser_login._pem_blocks_from_macos())


def test_linux_pem_blocks_read_system_bundle(monkeypatch, tmp_path):
    """Linux 读取发行版维护的 CA bundle。"""
    import agent_base.sso.browser_login as browser_login

    bundle = tmp_path / "ca-certificates.crt"
    bundle.write_text(_PEM_B, encoding="ascii")
    monkeypatch.setattr(browser_login, "LINUX_CA_FILES", (str(bundle),))
    assert browser_login._pem_blocks_from_linux() == [_PEM_B.strip() + "\n"]


def test_get_token_posts_client_code_and_exact_redirect_url():
    """getToken 只发 clientCode/redirectUrl，且 redirectUrl 与授权链接里的回跳地址一致。"""
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"access_token": None})

    manager = _manager("http://127.0.0.1:9",
                       http_transport=httpx.MockTransport(handler))
    started = manager.start()
    assert manager.exchange(started["client_code"]) is None

    assert len(seen) == 1 and seen[0].method == "POST"
    body = json.loads(seen[0].content)
    assert body == {"clientCode": started["client_code"],
                    "redirectUrl": started["callback_url"]}
    assert "client_code" not in body
    assert "client_code=" in body["redirectUrl"]

    query = urllib.parse.parse_qs(urllib.parse.urlparse(started["authorize_url"]).query)
    assert query["redirect_uri"][0] == body["redirectUrl"]


def test_mock_authorize_rejects_unknown_client_id():
    app = create_app()
    client = TestClient(app)
    resp = client.get("/ssoproxysvr/oauth2/authorize", params={
        "client_id": "wrong", "redirect_uri": f"{CALLBACK}?client_code=c",
        "scope": "1000", "response_type": "code", "scope_resource": "devuc"})
    assert resp.status_code == 400


def test_manager_state_isolation_and_unknown_client_code():
    manager = _manager("http://127.0.0.1:1", store=MemoryLoginStore())
    assert manager.status("unknown")["status"] == "unknown"
    with pytest.raises(ValueError, match="未知的 client_code"):
        manager.exchange("unknown")
    manager.fail("unknown", "boom")  # 不存在的 client_code 上失败是空操作，不崩溃
    assert manager.status("unknown")["status"] == "unknown"


def test_sqlite_store_survives_manager_restart(tmp_path):
    store = SqliteLoginStore(tmp_path)
    started = _manager("http://127.0.0.1:1", store=store).start()
    client_code = started["client_code"]
    # 新 manager 实例共享同一 SQLite 文件，仍能读到同一 pending 登录（修复进程级单例）。
    second = _manager("http://127.0.0.1:1", store=SqliteLoginStore(tmp_path))
    assert second.status(client_code)["status"] == "pending"
    second.succeed(client_code, "user-1")
    assert _manager("http://127.0.0.1:1", store=SqliteLoginStore(tmp_path)).status(client_code) \
        == {"status": "authenticated", "user_id": "user-1"}


def test_manager_full_flow_against_live_mock():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    endpoint = f"http://127.0.0.1:{port}"

    import uvicorn
    app = create_app()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.05)
    assert server.started
    try:
        manager = _manager(endpoint)
        started = manager.start()
        assert started["authorize_url"].startswith(endpoint + "/ssoproxysvr/oauth2/authorize")
        import urllib.parse
        parsed = urllib.parse.urlparse(started["authorize_url"])
        redirect_uri = urllib.parse.parse_qs(parsed.query)["redirect_uri"][0]
        assert f"client_code={started['client_code']}" in redirect_uri
        assert manager.start()["client_code"] != started["client_code"]  # 每次独立 client_code

        # 授权前轮询 → pending（getToken 200 + access_token=null）
        assert manager.exchange(started["client_code"]) is None

        import httpx
        with httpx.Client(follow_redirects=False, timeout=10) as client:
            page = client.get(started["authorize_url"])
            match = re.search(r'name="login_id" value="([^"]+)"', page.text)
            submitted = client.post(f"{endpoint}/ssoproxysvr/oauth2/authorize",
                                    data={"login_id": match.group(1), "account": "w000001",
                                          "password": "demo-pass-1"})
            assert submitted.status_code == 302

        identity = manager.exchange(started["client_code"])
        assert identity["w3account"] == "w000001"
        assert identity["department"] == "平台部"
        assert identity["name"] == "王伟"
        assert identity["region"] == "y"
        assert manager.status(started["client_code"])["status"] == "pending"  # exchange 不标记完成
    finally:
        server.should_exit = True
        thread.join(timeout=5)
