"""启动一个隔离的权限治理演示环境（仅本机、无需模型）。

它会：

1. 在 ``--data-dir``（默认 ``.agent-base/permission-demo``）创建一个假 runtime 配置；
2. 引导 ``admin`` 并写入 ``scripts/permission_demo_data.py`` 的演示数据；
3. 用 uvicorn 提供 Web UI，浏览器打开 ``/login`` 即可演示。

示例::

    python scripts/serve_permission_demo.py --port 8899
    # 浏览器访问 http://127.0.0.1:8899/login
    # 平台管理员：admin / demo-admin-pw
    # 演示成员：zhangwei / demo-pass-2026

这是本地演示环境，``--data-dir`` 之外的数据不会被读写。
"""
from __future__ import annotations

import argparse
import atexit
import json
import os
import shutil
import socket
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

PROJECT = Path(__file__).resolve().parents[1]
DEMO_DIR = PROJECT / ".agent-base" / "permission-demo"


def _write_config(target: Path) -> Path:
    target.mkdir(parents=True, exist_ok=True)
    config = target / "config.toml"
    if not config.is_file():
        fake = PROJECT / "tests" / "fixtures" / "fake_dsh.py"
        config.write_text(
            "[storage]\nroot=\"data\"\n"
            "[queue]\nmax_concurrent=2\n"
            "[web]\nhost=\"127.0.0.1\"\n"
            "[runtime]\nengine=\"dsh\"\n"
            "command=" + json.dumps([sys.executable, str(fake)]) + "\n"
            "model=\"fixture-model\"\neffort=\"high\"\ntimeout_seconds=15\n",
            encoding="utf-8")
    return config


def _serve_mock(app) -> int:
    """在后台线程启动一个本地 MCP mock，返回端口。"""
    import uvicorn
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                           log_level="critical"))
    threading.Thread(target=server.run, name=f"mock-{port}", daemon=True).start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.05)
    return port


def _seed_deployment(config, governance) -> dict:
    """一个“外部托管部署”演示记录，用来展示部署也能挂服务组。"""
    from agent_base.service_store import ServiceStore
    store = ServiceStore(config.data)
    if store.deployment("ticket-center") is None:
        store.create_deployment(
            "ticket-center", service_id="ticket-center", mode="external",
            config={"title": "工单中心", "owner": "演示运维", "description": "外部工单服务部署",
                    "tools": ["ticket_search", "ticket_create"],
                    "external_url": "https://ticket-center.example.invalid/mcp"})
    store.update_deployment("ticket-center", desired_state="running", publish_state="published",
                            observed_state="healthy", observed_at=time.time(),
                            verification="protocol_verified")
    group = next((item for item in governance.list_groups() if item["name"] == "工单服务组"), None)
    group_ids = [group["id"]] if group else []
    governance.store.set_deployment_groups("ticket-center", group_ids)
    return {"deployment_id": "ticket-center", "group_ids": group_ids}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=DEMO_DIR,
                        help="演示数据目录（默认 .agent-base/permission-demo）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8899)
    parser.add_argument("--reset", action="store_true",
                        help="启动前删除 data-dir 内的演示数据（只允许删除默认演示目录）")
    args = parser.parse_args(argv)

    target = args.data_dir.resolve()
    if args.reset:
        if target.name != "permission-demo" or target.parent.name != ".agent-base":
            raise SystemExit("--reset 只允许用于 .agent-base/permission-demo")
        shutil.rmtree(target, ignore_errors=True)

    config_path = _write_config(target)
    os.environ.setdefault("AGENT_BASE_ADMIN_PASSWORD", "demo-admin-pw")
    # P0 统一服务视图：演示环境先打开，生产保持默认关闭。
    os.environ.setdefault("AGENT_BASE_UNIFIED_SERVICES", "1")

    from agent_base.config import Config
    from agent_base.web import create_app
    from permission_demo_data import ensure_demo

    config = Config.load(config_path)
    app = create_app(config, background=False)
    summary = ensure_demo(app.state.governance)

    # 本地 mock 业务：真实 streamable-http MCP，页面健康检查/工具清单可用。
    from agent_base.mocks.business import ops_http_app, report_http_app, ticket_http_app
    from permission_demo_data import ensure_mock_services
    endpoints = {}
    for name, app_factory in (("ticket-mock", ticket_http_app),
                              ("report-mock", report_http_app),
                              ("ops-mock", ops_http_app)):
        port = _serve_mock(app_factory())
        endpoints[name] = f"http://127.0.0.1:{port}/mcp"
    summary["mocks"] = ensure_mock_services(app.state.governance, endpoints)
    summary["deployment"] = _seed_deployment(config, app.state.governance)

    # 让知识库卡片显示真实健康状态；进程随演示服务退出而停止。
    try:
        from first_party.knowledge.backend.service import KnowledgeService
        knowledge = KnowledgeService(config)
        knowledge.ensure(explicit=True)
        atexit.register(knowledge.stop)
        from first_party.knowledge.backend.knowledge import Knowledge
        store = Knowledge(config)
        if not store.namespaces():
            namespace = store.save_namespace({
                "slug": "ops", "name": "运维知识", "description": "演示项目：发布与故障响应"})
            store.publish(namespace["id"], {
                "title": "上线发布流程",
                "summary": "从准备、发布到回滚的标准流程。",
                "body_markdown": "## 准备\n\n- 确认变更单与回滚方案\n\n## 发布\n\n- 灰度 10% → 50% → 100%\n\n## 回滚\n\n- 指标异常时立即回滚上一版本",
                "topic_path": "发布", "slug": "release-process", "tags": ["演示", "发布"]})
            store.publish(namespace["id"], {
                "title": "故障响应手册",
                "summary": "发现、止损、复盘的三段式响应。",
                "body_markdown": "## 发现\n\n确认影响面与告警。\n\n## 止损\n\n先恢复，再定位。\n\n## 复盘\n\n记录时间线与改进项。",
                "topic_path": "稳定性", "slug": "incident-response", "tags": ["演示", "稳定性"]})
    except Exception as error:  # 演示环境允许知识服务不可用，不影响服务目录
        print(f"知识库 MCP 未启动：{error}", file=sys.stderr)

    import uvicorn
    print(f"权限治理演示环境：http://{args.host}:{args.port}/login", flush=True)
    print(f"平台管理员：admin / {os.environ['AGENT_BASE_ADMIN_PASSWORD']}", flush=True)
    print(f"演示成员：zhangwei / {summary['password']}", flush=True)
    print("Mock 业务：ticket-mock / report-mock / ops-mock（真实 MCP 工具）", flush=True)
    print(f"数据目录：{target}", flush=True)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
