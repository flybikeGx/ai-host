"""模拟 OIDC Provider 与 BrowserLoginManager 的 PKCE 授权码流程与约束验证。

覆盖：发现文档、完整 code 交换、PKCE(S256) 必填、redirect_uri 白名单、授权码
单次使用、错误 code_verifier 拒绝、按 state 隔离。
"""
from __future__ import annotations

import re
import urllib.parse

import httpx
import pytest
from fastapi.testclient import TestClient

from agent_base.sso.browser_login import BrowserLoginManager
from agent_base.sso.mock_oss import create_app
from agent_base.sso.oidc import pkce_challenge, pkce_verifier

CALLBACK = "http://127.0.0.1:8765/api/auth/oss/browser/callback"


def _start_authorize(client: TestClient, **overrides):
    verifier = pkce_verifier()
    params = {"client_id": "agent-base", "redirect_uri": CALLBACK, "response_type": "code",
              "scope": "openid profile", "state": "state-abcdefgh", "nonce": "nonce-xyz",
              "code_challenge": pkce_challenge(verifier), "code_challenge_method": "S256"}
    params.update(overrides)
    return client.get("/auth/authorize", params=params, follow_redirects=False), verifier


def _login_and_get_code(client: TestClient, authorize_response) -> tuple[str, str]:
    match = re.search(r'name="login_id" value="([^"]+)"', authorize_response.text)
    assert match, "授权页缺少 login_id 隐藏字段"
    submitted = client.post("/auth/authorize",
                            data={"login_id": match.group(1), "account": "w000001",
                                  "password": "demo-pass-1"}, follow_redirects=False)
    assert submitted.status_code == 302, submitted.text
    query = urllib.parse.parse_qs(urllib.parse.urlparse(submitted.headers["location"]).query)
    return query["code"][0], query["state"][0]


def _token_data(code: str, verifier: str) -> dict:
    return {"client_id": "agent-base", "grant_type": "authorization_code",
            "code": code, "redirect_uri": CALLBACK, "code_verifier": verifier}


def test_discovery_and_full_pkce_exchange():
    app = create_app(redirect_uris=[CALLBACK])
    client = TestClient(app)

    discovery = client.get("/.well-known/openid-configuration").json()
    assert discovery["issuer"].startswith("http://")
    assert discovery["authorization_endpoint"].endswith("/auth/authorize")
    assert discovery["token_endpoint"].endswith("/auth/token")
    assert discovery["jwks_uri"].endswith("/.well-known/jwks.json")
    assert discovery["code_challenge_methods_supported"] == ["S256"]

    response, verifier = _start_authorize(client)
    code, state = _login_and_get_code(client, response)
    assert state == "state-abcdefgh"

    token_resp = client.post("/auth/token", data=_token_data(code, verifier))
    assert token_resp.status_code == 200, token_resp.text
    tokens = token_resp.json()
    assert tokens["access_token"] and tokens["id_token"]
    assert tokens["token_type"] == "Bearer"

    detail = client.get("/auth/userinfo", headers={"Authorization": "Bearer " + tokens["access_token"]})
    assert detail.json()["w3account"] == "w000001"
    assert detail.json()["department"] == "平台部"
    assert detail.json()["name"] == "王伟"


def test_authorize_rejects_missing_pkce_challenge():
    app = create_app(redirect_uris=[CALLBACK])
    client = TestClient(app)
    response, _ = _start_authorize(client, code_challenge="")
    assert response.status_code == 302
    assert "error=invalid_request" in response.headers["location"]


def test_authorize_rejects_unknown_redirect_uri():
    app = create_app(redirect_uris=[CALLBACK])
    client = TestClient(app)
    response, _ = _start_authorize(client, redirect_uri="http://evil.invalid/callback")
    assert response.status_code == 400


def test_token_rejects_wrong_code_verifier():
    app = create_app(redirect_uris=[CALLBACK])
    client = TestClient(app)
    response, _ = _start_authorize(client)
    code, _ = _login_and_get_code(client, response)
    token_resp = client.post("/auth/token", data=_token_data(code, "wrong-verifier-000000000000000000000000"))
    assert token_resp.status_code == 400


def test_authorization_code_single_use():
    app = create_app(redirect_uris=[CALLBACK])
    client = TestClient(app)
    response, verifier = _start_authorize(client)
    code, _ = _login_and_get_code(client, response)
    data = _token_data(code, verifier)
    assert client.post("/auth/token", data=data).status_code == 200
    assert client.post("/auth/token", data=data).status_code == 400


def test_manager_state_isolation():
    manager = BrowserLoginManager("http://127.0.0.1:1", client_id="agent-base", redirect_uri=CALLBACK)
    assert manager.status("unknown")["status"] == "unknown"
    with pytest.raises(ValueError, match="未知的登录 state"):
        manager.resolve("code", "unknown")
    manager.fail("unknown", "boom")  # 不存在的 state 上失败是空操作，不崩溃
    assert manager.status("unknown")["status"] == "unknown"


def test_manager_full_flow_against_live_mock():
    import socket
    import threading
    import time

    import uvicorn

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    endpoint = f"http://127.0.0.1:{port}"

    app = create_app(redirect_uris=[CALLBACK])
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.05)
    assert server.started
    try:
        manager = BrowserLoginManager(endpoint, client_id="agent-base", redirect_uri=CALLBACK)
        started = manager.start()
        assert started["authorize_url"].startswith(endpoint + "/auth/authorize")
        assert manager.start()["state"] != started["state"]  # 每次登录独立 state
        with httpx.Client(follow_redirects=False, timeout=10) as client:
            page = client.get(started["authorize_url"])
            match = re.search(r'name="login_id" value="([^"]+)"', page.text)
            submitted = client.post(f"{endpoint}/auth/authorize",
                                    data={"login_id": match.group(1), "account": "w000001",
                                          "password": "demo-pass-1"})
            query = urllib.parse.parse_qs(urllib.parse.urlparse(submitted.headers["location"]).query)
        identity = manager.resolve(query["code"][0], query["state"][0])
        assert identity["sub"] == "w000001"
        assert identity["w3account"] == "w000001"
        assert identity["department"] == "平台部"
        assert identity["name"] == "王伟"
        assert identity["region"] == "y"
        assert manager.status(started["state"])["status"] == "pending"  # resolve 不标记完成
    finally:
        server.should_exit = True
        thread.join(timeout=5)
