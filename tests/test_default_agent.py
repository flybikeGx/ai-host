"""Default Agent and per-user OpenAI-compatible endpoints, through the real app.

The executor runs as a real subprocess against tests/fixtures/fake_dsh.py, so
the assertions cover the composed dsh patch, the prompt and the CLI
environment rather than mocked internals.
"""
import json
import time

import pytest
import yaml
from fastapi.testclient import TestClient

from agent_base.engines import JsEnvironment, PatchLoader, USER_CREDENTIAL_ENV, USER_ENDPOINT_URL_ENV
from agent_base.guardian import GUARDIAN_DISABLED_ROWS
from agent_base.web import create_app

PASSWORD = "fixture-member-password"
USER_KEY = "fixture-user-endpoint-key"


@pytest.fixture
def app_state(config, monkeypatch):
    monkeypatch.setenv("AGENT_BASE_ADMIN_PASSWORD", "fixture-browser-password")
    monkeypatch.delenv("AGENT_BASE_WEB_TOKEN", raising=False)
    app = create_app(config, background=False)
    gov = app.state.governance
    default = gov.store.get_domain_by_code("default")
    users = {}
    for name, role in (("viewer", "viewer"), ("dev", "developer")):
        user = gov.create_user(name, password=PASSWORD, home_domain_id=default["id"])
        gov.add_membership(user["id"], default["id"])
        gov.grant_role(user["id"], gov.store.get_role_by_name(role)["id"], domain_id=default["id"])
        users[name] = user
    no_chat = gov.create_role("files-only", permissions=["file.read"])
    user = gov.create_user("nochat", password=PASSWORD, home_domain_id=default["id"])
    gov.add_membership(user["id"], default["id"])
    gov.grant_role(user["id"], no_chat["id"], domain_id=default["id"])
    with TestClient(app) as client:
        yield {"app": app, "client": client, "config": config, "users": users}


def login(client, username):
    client.post("/api/auth/logout")
    response = client.post("/api/auth/login", json={"username": username, "password": PASSWORD})
    assert response.status_code == 200, response.text


def wait_turn(client, chat_id, timeout=60):
    until = time.time() + timeout
    while time.time() < until:
        snapshot = client.get(f"/api/conversations/{chat_id}").json()
        turns = snapshot["turns"]
        if turns and turns[-1]["status"] not in {"queued", "running"}:
            return turns[-1]
        time.sleep(0.3)
    raise AssertionError("turn did not finish")


def turn_patch(config, chat_id):
    turns = sorted((config.data / "conversations" / chat_id / "turns").iterdir(), key=lambda p: p.stat().st_mtime)
    return yaml.load((turns[-1] / "runtime.patch.yml").read_text(), Loader=PatchLoader)


def test_viewer_chats_with_default_agent_without_extra_tools(app_state):
    client, config = app_state["client"], app_state["config"]
    login(client, "viewer")
    targets = client.get("/api/chat/targets").json()
    ids = [item["id"] for item in targets["targets"]]
    assert "default" in ids and "admin" not in ids
    assert targets["defaults"] == {"model": "fixture-model", "effort": "high"}

    chat = client.post("/api/conversations", json={"target": "default"})
    assert chat.status_code == 201, chat.text
    chat_id = chat.json()["id"]
    assert chat.json()["spec"]["runtime"].get("provider", "deepseek-official") == "deepseek-official"
    sent = client.post(f"/api/conversations/{chat_id}/messages", json={"text": "你好", "client_key": "k1"})
    assert sent.status_code == 202, sent.text
    turn = wait_turn(client, chat_id)
    assert turn["status"] == "succeeded", turn
    # Default Agent turns never claim a repository Run slot.
    assert turn["run_id"] is None

    captured = json.loads((config.data / "conversations" / chat_id / "workspace/captured-input.json").read_text())
    assert "Default Agent" in captured["prompt"] and "你好" in captured["prompt"]
    rows = turn_patch(config, chat_id)
    disabled = {row["id"] for row in rows if row.get("disabled")}
    assert set(GUARDIAN_DISABLED_ROWS) <= disabled
    servers = {plugin["config"]["serverName"] for row in rows for plugin in row.get("insert", [])}
    assert "admin" not in servers and "local" not in servers and "info-board" not in servers
    assert servers <= {"file-hub", "knowledge", "interact"} and {"file-hub", "interact"} <= servers
    assert "ask_user" in captured["prompt"] and "todo_write" in captured["prompt"]

    # The viewer role has no task.write / agent.cancel, yet owns this chat.
    assert client.post(f"/api/conversations/{chat_id}/stop").status_code == 200
    assert client.patch(f"/api/conversations/{chat_id}", json={"title": "改名"}).status_code == 200
    assert any(item["id"] == chat_id for item in client.get("/api/conversations").json())


def test_default_agent_needs_agent_read_and_rejects_repo_fallback(app_state):
    client = app_state["client"]
    login(client, "nochat")
    assert client.get("/api/chat/targets").status_code == 403
    assert client.post("/api/conversations", json={"target": "default"}).status_code == 403
    login(client, "viewer")
    # The agent.read fallback is only for Default Agent chats; a viewer still
    # cannot drive other conversations it does not own.
    assert client.get("/api/conversations/does-not-exist").status_code in {403, 404}


def test_personal_endpoint_tracks_the_user_on_existing_conversations(app_state):
    client, config = app_state["client"], app_state["config"]
    login(client, "dev")
    assert client.get("/api/me/model-settings").json()["configured"] is False
    chat = client.post("/api/conversations", json={"target": "default"}).json()
    chat_id = chat["id"]
    assert chat["spec"]["runtime"]["model"] == "fixture-model"

    first_url = "http://127.0.0.1:9/v1"
    second_url = "http://127.0.0.1:10/v1"
    saved = client.put("/api/me/model-settings", json={
        "base_url": first_url + "/", "model": "local-model", "api_key": USER_KEY})
    assert saved.status_code == 200, saved.text
    assert saved.json()["has_api_key"] and saved.json()["base_url"] == first_url
    assert USER_KEY not in saved.text
    assert USER_KEY not in client.get("/api/me/model-settings").text
    defaults = client.get("/api/chat/targets").json()["defaults"]
    assert defaults == {"model": "local-model", "effort": None, "user_endpoint": True}

    new_chat = client.post("/api/conversations", json={"target": "default", "model": "ignored"}).json()
    assert new_chat["spec"]["runtime"]["model"] == "fixture-model"
    assert first_url not in json.dumps(new_chat)

    def send_and_capture(client_key):
        client.post(f"/api/conversations/{chat_id}/messages", json={"text": "hi", "client_key": client_key})
        turn = wait_turn(client, chat_id)
        assert turn["status"] == "succeeded", turn
        captured = config.data / "conversations" / chat_id / "workspace/captured-input.json"
        return json.loads(captured.read_text())

    captured = send_and_capture("k1")
    native_id = client.get(f"/api/conversations/{chat_id}").json()["conversation"]["native_id"]
    assert captured["selection"]["provider"] == "user-endpoint"
    assert captured["selection"]["model"] == "local-model"
    assert captured["user_endpoint_credential"] == USER_KEY
    assert captured["user_endpoint_url"] == first_url
    profile = next(row["config"]["providers"]["user-endpoint"] for row in turn_patch(config, chat_id)
                   if row.get("id") == "llm-pi-ai")
    assert profile["baseURL"] == JsEnvironment(USER_ENDPOINT_URL_ENV)
    assert profile["apiKeyEnv"] == USER_CREDENTIAL_ENV

    saved = client.put("/api/me/model-settings", json={"base_url": second_url, "model": "new-model"})
    assert not saved.json()["has_api_key"]
    captured = send_and_capture("k2")
    assert captured["selection"]["model"] == "new-model"
    assert captured["user_endpoint_url"] == second_url
    assert captured["user_endpoint_credential"] is None
    assert client.get(f"/api/conversations/{chat_id}").json()["conversation"]["native_id"] == native_id

    for path in (config.data / "conversations" / chat_id).rglob("*"):
        if path.is_file() and path.name != "captured-input.json":
            for value in (USER_KEY, first_url, second_url):
                assert value.encode() not in path.read_bytes(), path

    assert not client.put("/api/me/model-settings", json={
        "enabled": False, "base_url": second_url, "model": "new-model"}).json()["enabled"]
    assert send_and_capture("k3")["selection"]["model"] == "fixture-model"
    assert client.delete("/api/me/model-settings").json()["configured"] is False
    assert send_and_capture("k4")["user_endpoint_url"] is None

    login(client, "viewer")
    assert client.get("/api/me/model-settings").json()["configured"] is False


def test_migration_removes_legacy_personal_endpoint_snapshots(app_state):
    client, config = app_state["client"], app_state["config"]
    login(client, "dev")
    chat = client.post("/api/conversations", json={"target": "default"}).json()
    from agent_base.conversations import Conversations

    conversations = Conversations(config)
    spec = {**chat["spec"], "runtime": {"provider": "user-endpoint", "user_endpoint": True,
                                        "providers": {"user-endpoint": {"base_url": "http://old.invalid"}}}}
    with conversations.store.connection() as conn:
        conn.execute("UPDATE conversations SET spec=? WHERE id=?", (json.dumps(spec), chat["id"]))
        run_id = conversations.store.insert(conn, {**spec, "kind": "conversation"})
    conversations.migrate_personal_routes()
    assert conversations.get(chat["id"])["spec"]["runtime"]["model"] == "fixture-model"
    assert conversations.store.get(run_id)["spec"]["runtime"]["model"] == "fixture-model"


@pytest.mark.parametrize("payload", [
    {"base_url": "ftp://example.invalid/v1", "model": "m"},
    {"base_url": "http://user:pw@example.invalid/v1", "model": "m"},
    {"base_url": "http://example.invalid/v1?x=1", "model": "m"},
    {"base_url": "http://example.invalid/v1", "model": "bad model; rm"},
    {"base_url": "http://example.invalid/v1", "model": "m", "api": "anthropic-messages"},
])
def test_personal_endpoint_validation(app_state, payload):
    client = app_state["client"]
    login(client, "dev")
    assert client.put("/api/me/model-settings", json=payload).status_code in {400, 422}
    assert client.get("/api/me/model-settings").json()["configured"] is False


def test_default_agent_gets_read_only_knowledge_binding(app_state):
    from first_party.knowledge.backend.knowledge import Knowledge
    client, config = app_state["client"], app_state["config"]
    knowledge = Knowledge(config)
    namespace = knowledge.save_namespace({"slug": "team", "name": "Team", "enabled": True})
    login(client, "viewer")
    chat_id = client.post("/api/conversations", json={"target": "default"}).json()["id"]
    client.post(f"/api/conversations/{chat_id}/messages", json={"text": "查一下知识库", "client_key": "k1"})
    assert wait_turn(client, chat_id)["status"] == "succeeded"
    binding = knowledge.binding("default")
    assert binding["read_namespace_ids"] == [namespace["id"]] and binding["submit_namespace_ids"] == []
    servers = {plugin["config"]["serverName"] for row in turn_patch(config, chat_id) for plugin in row.get("insert", [])}
    assert servers == {"file-hub", "knowledge", "interact"}
    # An administrator's later change (here: disabling) is never overwritten.
    knowledge.bind("default", {"read_namespace_ids": [namespace["id"]], "enabled": False,
                               "expected_revision": binding["revision"]})
    client.post(f"/api/conversations/{chat_id}/messages", json={"text": "再查", "client_key": "k2"})
    assert wait_turn(client, chat_id)["status"] == "succeeded"
    assert knowledge.binding("default")["enabled"] is False


def test_bridge_script_download_requires_sign_in(app_state):
    client = app_state["client"]
    client.post("/api/auth/logout")
    assert client.get("/api/me/model-settings/bridge-script").status_code == 401
    login(client, "dev")
    response = client.get("/api/me/model-settings/bridge-script")
    assert response.status_code == 200
    assert "attachment" in response.headers["content-disposition"]
    assert "local_model_bridge.py" in response.headers["content-disposition"]
    assert "def local_endpoint" in response.text
