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
import json
import os
import shutil
import sys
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

    from agent_base.config import Config
    from agent_base.web import create_app
    from permission_demo_data import ensure_demo

    config = Config.load(config_path)
    app = create_app(config, background=False)
    summary = ensure_demo(app.state.governance)

    import uvicorn
    print(f"权限治理演示环境：http://{args.host}:{args.port}/login", flush=True)
    print(f"平台管理员：admin / {os.environ['AGENT_BASE_ADMIN_PASSWORD']}", flush=True)
    print(f"演示成员：zhangwei / {summary['password']}", flush=True)
    print(f"数据目录：{target}", flush=True)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
