import asyncio
import json
import os
import subprocess
import time
from pathlib import Path

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from agent_base.admin import Admin
from agent_base.conversations import Conversations
from agent_base.engines import JsEnvironment, PatchLoader
from first_party.file_hub.backend.filehub import FileHub
from first_party.file_hub.backend.service import FileHubService
from agent_base.scheduler import Scheduler
from agent_base.service import Service
from agent_base.service_resolver import ServiceResolver
from agent_base.service_store import ServiceStore
from agent_base.web import create_app


def plugins(patch):
    rows = yaml.load(patch.read_text(encoding="utf-8"), Loader=PatchLoader) or []
    return [plugin for row in rows for plugin in row.get("insert", [])]


def file_hub_mounts(patch):
    return [plugin for plugin in plugins(patch)
            if plugin.get("config", {}).get("serverName") == "file-hub"]


def assert_mount(patch, prompt, workspace=None):
    mounts = file_hub_mounts(patch)
    assert len(mounts) == 1
    config = mounts[0]["config"]
    assert config["transport"] == "streamable-http"
    assert config["failOnStartupError"] is False
    reference = config["headers"]["Authorization"]
    assert isinstance(reference, JsEnvironment)
    assert reference.name == "AGENT_BASE_FILE_HUB_AUTH"
    assert "Bearer " not in patch.read_text(encoding="utf-8")
    assert "文件中转站 file-hub" in prompt
    if workspace is not None:
        catalog = json.loads((workspace / ".agent/resources.json").read_text(encoding="utf-8"))
        assert catalog["file_hub"]["available"] is True
    return config


def assert_file_spaces_artifact(workspace):
    result = json.loads((workspace / "artifacts/file-hub.json").read_text(encoding="utf-8"))
    assert result["server"] == "file-hub"
    assert "file_domains" in result["tools"]
    assert any(domain["domain"] == "default" for domain in result["domains"])
    return result


def make_agent_repo(tmp_path, schema):
    root = tmp_path / f"file-hub-agent-v{schema}"
    root.mkdir()
    (root / "AGENTS.md").write_text("使用本轮明确提供的资源，不编造工具结果。\n", encoding="utf-8")
    (root / "entrypoint.md").write_text("FIXTURE_FILE_HUB\n", encoding="utf-8")
    manifest = {
        "schema_version": schema,
        "package": {"name": f"file-hub-v{schema}", "version": "0.1.0"},
        "task": {"default": "FIXTURE_FILE_HUB"},
        "completion": {"artifacts": [{"path": "artifacts/file-hub.json", "min_bytes": 10}]},
    }
    if schema == 3:
        manifest.update(kind="agent", services=[])
    (root / "agent.yaml").write_text(yaml.safe_dump(manifest, allow_unicode=True), encoding="utf-8")
    subprocess.run(["git", "init", "--quiet", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(root), "-c", "user.name=Fixture",
                    "-c", "user.email=fixture@example.invalid", "-c", "core.hooksPath=" + os.devnull,
                    "commit", "--quiet", "-m", "file hub runtime fixture"], check=True)
    return root


def wait_turn(chats, turn_id, seconds=30):
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        chats.reconcile()
        turn = chats.turn(turn_id)
        if turn["status"] not in {"queued", "running"}:
            return turn
        time.sleep(0.05)
    raise AssertionError(chats.turn(turn_id))


def seed_external_deployment(config, source, alias="tickets"):
    config.data.mkdir(parents=True, exist_ok=True)
    store = ServiceStore(config.data)
    store.create_deployment(
        "generic-external", service_id="ticket-center", mode="external",
        config={"contract": "ticket-center/v1", "tools": ["ticket_search"]},
        endpoint="http://127.0.0.1:1/mcp",
    )
    store.update_deployment("generic-external", desired_state="running", publish_state="published")
    agent = store.ensure_agent_identity(source=source, name=source, kind="builtin" if source == "admin" else "repo")
    binding = store.save_binding(
        agent_id=agent["id"], deployment_id="generic-external", alias=alias,
        service_id="ticket-center", contract="ticket-center/v1", tools=["ticket_search"],
    )
    return store, agent, binding


async def call_file_domains(config, bearer):
    async with httpx.AsyncClient(headers={"Authorization": bearer}, trust_env=False, timeout=10) as client:
        async with streamable_http_client(config["url"], http_client=client) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                answer = await session.call_tool("file_domains", {})
                assert not answer.isError, answer
                return json.loads(answer.content[0].text)


def test_direct_resolver_mounts_all_callers_without_leaking_or_restarting(config, tmp_path):
    private_content = b"file contents must never enter the runtime catalog"
    FileHub(config).put("default", "private/data.txt", private_content)
    resolver = ServiceResolver(config)
    service = FileHubService(config)
    entries = [
        ("v2", {"schema_version": 2}, {"repo_id": "a" * 16}, None),
        ("v3", {"schema_version": 3, "kind": "agent", "services": []}, {"repo_id": "b" * 16}, None),
        ("admin", None, None, "admin"),
    ]
    pids = []
    last = None
    for label, manifest, installation, actor in entries:
        patch = tmp_path / f"{label}.patch.yml"
        patch.write_text("[]\n", encoding="utf-8")
        workspace = tmp_path / label
        workspace.mkdir()
        env = {}
        prompt = resolver.attach(
            patch=patch, env=env, workspace=workspace, manifest=manifest,
            installation=installation, actor=actor, deadline=time.time() + 60,
        )
        mounted = assert_mount(patch, prompt, workspace)
        bearer = env["AGENT_BASE_FILE_HUB_AUTH"]
        assert bearer.startswith("Bearer ")
        raw_token = bearer.removeprefix("Bearer ")
        resources_text = (workspace / ".agent/resources.json").read_text(encoding="utf-8")
        for exposed in (patch.read_text(encoding="utf-8"), prompt, resources_text):
            assert raw_token not in exposed
            assert private_content.decode() not in exposed
        assert [name for name, value in env.items() if raw_token in value] == ["AGENT_BASE_FILE_HUB_AUTH"]
        catalog = json.loads(resources_text)["file_hub"]
        assert set(catalog) == {"server", "available", "domains", "limits", "tools", "cli"}
        assert {"file_domains", "file_put", "file_get", "file_copy", "file_download_url"} <= set(catalog["tools"])
        assert env["AGENT_BASE_FILE_HUB_URL"].startswith("http://127.0.0.1:")
        assert Path(env["AGENT_BASE_FILE_HUB_CLI"]).is_file()
        assert catalog["limits"]["file_put_bytes"] == 1024 * 1024
        assert catalog["limits"]["max_file_bytes"] == 10 * 1024 ** 3
        assert catalog["limits"]["default_quota_bytes"] == 100 * 1024 ** 3
        assert any(domain["domain"] == "default" for domain in catalog["domains"])
        status = service.status()
        assert status["state"] == "healthy"
        pids.append(status["pid"])
        last = mounted, bearer
    assert len(set(pids)) == 1
    result = asyncio.run(call_file_domains(*last))
    assert any(domain["domain"] == "default" for domain in result["domains"])


@pytest.mark.parametrize("mode", ["disabled", "stopped"])
def test_unavailable_file_hub_is_fail_soft_and_generic_service_still_mounts(config, tmp_path, mode):
    if mode == "disabled":
        config.file_hub["enabled"] = False
    else:
        service = FileHubService(config)
        service.ensure()
        assert service.stop()["state"] == "disabled"
    seed_external_deployment(config, "admin")
    patch = tmp_path / "runtime.patch.yml"
    patch.write_text("[]\n", encoding="utf-8")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = {"FIXTURE_UNCHANGED": "yes"}
    prompt = ServiceResolver(config).attach(
        patch=patch, env=env, workspace=workspace, manifest=None, installation=None,
        actor="admin", deadline=time.time() + 60,
    )
    assert "本轮文件中转站不可用" in prompt
    assert "共享服务 tickets" in prompt
    assert file_hub_mounts(patch) == []
    assert "AGENT_BASE_FILE_HUB_AUTH" not in env
    assert env["FIXTURE_UNCHANGED"] == "yes"
    assert env["AGENT_BASE_SERVICE_TICKETS_AUTH"].startswith("Bearer ")
    assert sum(plugin["config"]["serverName"] == "tickets" for plugin in plugins(patch)) == 1
    catalog = json.loads((workspace / ".agent/resources.json").read_text(encoding="utf-8"))
    assert catalog["file_hub"]["available"] is False
    assert catalog["file_hub"]["domains"] == []
    assert [service["alias"] for service in catalog["services"]] == ["tickets"]


@pytest.mark.parametrize("required", [True, False])
def test_file_hub_availability_does_not_change_required_service_semantics(config, tmp_path, required):
    config.file_hub["enabled"] = False
    repo_id = "c" * 16
    config.data.mkdir(parents=True, exist_ok=True)
    ServiceStore(config.data).ensure_agent_identity(source="repo:" + repo_id, name="required-agent")
    manifest = {"schema_version": 3, "kind": "agent", "services": [{
        "alias": "tickets", "service": "ticket-center", "contract": "ticket-center/v1",
        "permissions": ["ticket_search"], "required": required,
    }]}
    patch = tmp_path / f"required-{required}.patch.yml"
    patch.write_text("[]\n", encoding="utf-8")
    workspace = tmp_path / f"workspace-{required}"
    workspace.mkdir()
    env = {}
    if required:
        with pytest.raises(ValueError, match="必需的共享服务 tickets 不可用"):
            ServiceResolver(config).attach(
                patch=patch, env=env, workspace=workspace, manifest=manifest,
                installation={"repo_id": repo_id}, deadline=time.time() + 60,
            )
        assert file_hub_mounts(patch) == []
        assert "AGENT_BASE_FILE_HUB_AUTH" not in env
    else:
        prompt = ServiceResolver(config).attach(
            patch=patch, env=env, workspace=workspace, manifest=manifest,
            installation={"repo_id": repo_id}, deadline=time.time() + 60,
        )
        assert "共享服务 tickets 本轮不可用" in prompt
        assert "本轮文件中转站不可用" in prompt
        assert plugins(patch) == []
        catalog = json.loads((workspace / ".agent/resources.json").read_text(encoding="utf-8"))
        assert catalog["services"] == []
        assert catalog["file_hub"]["available"] is False


def test_file_hub_alias_conflict_is_explicit(config, tmp_path):
    repo_id = "d" * 16
    seed_external_deployment(config, "repo:" + repo_id, alias="file-hub")
    patch = tmp_path / "conflict.patch.yml"
    patch.write_text("[]\n", encoding="utf-8")
    env = {}
    with pytest.raises(ValueError, match="共享服务别名 file-hub 与内置文件中转站冲突"):
        ServiceResolver(config).attach(
            patch=patch, env=env, workspace=None,
            manifest={"schema_version": 3, "kind": "agent", "services": [{
                "alias": "file-hub", "service": "ticket-center", "contract": "ticket-center/v1",
                "permissions": ["ticket_search"], "required": True,
            }]},
            installation={"repo_id": repo_id}, deadline=time.time() + 60,
        )
    assert "AGENT_BASE_FILE_HUB_AUTH" not in env


@pytest.mark.parametrize("schema", [2, 3])
def test_actual_background_service_run_calls_file_hub(config, repositories, tmp_path, schema):
    repo = make_agent_repo(tmp_path, schema)
    service = Service(config)
    job = service.submit(str(repo))
    final = service.wait(job["id"], 40)
    assert final["status"] == "succeeded", final
    root = Path(final["root"])
    workspace = Path(final["workspace"])
    assert_mount(root / "runtime.patch.yml", (root / "prompt.txt").read_text(encoding="utf-8"), workspace)
    assert_file_spaces_artifact(workspace)
    artifact = next(item for item in final["result"]["artifacts"]
                    if item["relative_path"] == "artifacts/file-hub.json")
    assert_file_spaces_artifact(Path(artifact["path"]).parent.parent)


def test_actual_cron_dispatch_calls_file_hub(config, repositories, tmp_path):
    repo = make_agent_repo(tmp_path, 3)
    scheduler = Scheduler(config)
    scheduler.register("file-hub-cron", str(repo), cron="* * * * *", now=0, timeout_seconds=30)
    work = scheduler.work("file-hub-cron")
    triggered = scheduler.cron_tick(now=work["next_due"])
    assert len(triggered) == 1 and triggered[0]["disposition"] == "queued"
    run_id = triggered[0]["run_id"]
    assert scheduler.dispatch() == [run_id]
    final = scheduler.service.wait(run_id, 40)
    assert final["status"] == "succeeded", final
    root = Path(final["root"])
    assert_mount(root / "runtime.patch.yml", (root / "prompt.txt").read_text(encoding="utf-8"))
    report = json.loads((root / "report.json").read_text(encoding="utf-8"))
    assert report["activation"]["source"] == "cron"
    artifact = next(item for item in final["result"]["artifacts"]
                    if item["relative_path"] == "artifacts/file-hub.json")
    assert_file_spaces_artifact(Path(artifact["path"]).parent.parent)


def test_admin_entry_calls_file_hub(config):
    admin = Admin(config, session="file-hub-runtime")
    assert admin.turn("FIXTURE_FILE_HUB") == "fixture completed"
    turns = list(admin.root.glob("turn-*"))
    assert len(turns) == 1
    assert_mount(turns[0] / "runtime.patch.yml",
                 (turns[0] / "prompt.txt").read_text(encoding="utf-8"), admin.workspace)
    assert_file_spaces_artifact(admin.workspace)


def test_web_repo_v2_v3_and_admin_conversations_call_file_hub(config, repositories, tmp_path, monkeypatch):
    monkeypatch.delenv("AGENT_BASE_WEB_TOKEN", raising=False)
    monkeypatch.delenv("AGENT_BASE_ADMIN_PASSWORD", raising=False)
    repos = [make_agent_repo(tmp_path, schema) for schema in (2, 3)]
    chats = Conversations(config)
    with TestClient(create_app(config, background=False)) as client:
        targets = ["admin"]
        for repo in repos:
            response = client.post("/api/repos/install", json={"origin": str(repo)})
            assert response.status_code == 201, response.text
            targets.append(response.json()["id"])
        for index, target in enumerate(targets):
            created = client.post("/api/conversations", json={"target": target})
            assert created.status_code == 201, created.text
            chat_id = created.json()["id"]
            sent = client.post(f"/api/conversations/{chat_id}/messages", json={
                "text": "FIXTURE_FILE_HUB", "client_key": f"file-hub-{index}",
            })
            assert sent.status_code == 202, sent.text
            final = wait_turn(chats, sent.json()["id"])
            assert final["status"] == "succeeded", final
            root = Path(final["root"])
            workspace = config.data / "conversations" / chat_id / "workspace"
            assert_mount(root / "runtime.patch.yml",
                         (root / "prompt.txt").read_text(encoding="utf-8"), workspace)
            assert_file_spaces_artifact(workspace)


def test_file_hub_config_defaults_public_url_and_validation(tmp_path):
    import sys as _sys

    def load(text):
        file = tmp_path / 'config.toml'
        file.write_text(text, encoding='utf-8')
        from agent_base.config import Config
        return Config.load(file)

    base = ('[storage]\nroot="data"\n[queue]\nmax_concurrent=2\n[runtime]\nengine="dsh"\ncommand='
            + json.dumps([_sys.executable, str(Path(__file__).resolve().parents[3] / 'tests' / 'fixtures' / 'fake_dsh.py')])
            + '\nmodel="fixture-model"\neffort="high"\ntimeout_seconds=15\n')
    default = load(base)
    assert default.file_hub['enabled'] is True
    configured = load(base + '[file_hub]\nenabled = true\npublic_url = "https://files.example.com/"\n')
    assert configured.file_hub['public_url'] == 'https://files.example.com'
    assert configured.file_hub['upload_ttl_seconds'] == 7 * 24 * 60 * 60
    for invalid in ('[file_hub]\nenabled = "yes"\n',
                    '[file_hub]\npublic_url = "ftp://files.example.com"\n',
                    '[file_hub]\nunknown = 1\n',
                    '[file_hub]\nupload_ttl_seconds = 5\n'):
        with pytest.raises(ValueError):
            load(base + invalid)


def test_cli_reports_and_controls_the_file_hub(config):
    import subprocess
    import sys as _sys

    def run(action):
        argv = [_sys.executable, '-m', 'agent_base.cli', '--config', str(config.path), 'filehub', action]
        env = {**os.environ, 'PYTHONPATH': os.pathsep.join([str(Path(__file__).resolve().parents[3] / 'src'),
                                            str(Path(__file__).resolve().parents[3])])}
        result = subprocess.run(argv, capture_output=True, text=True, timeout=120, env=env)
        assert result.returncode == 0, result.stderr
        return json.loads(result.stdout)

    assert run('status')['state'] == 'down'
    started = run('start')
    assert started['state'] == 'healthy' and started['endpoint'].endswith('/mcp')
    assert run('status')['state'] == 'healthy'
    assert run('stop')['state'] == 'disabled'
