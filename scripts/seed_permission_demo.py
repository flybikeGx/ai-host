"""把权限治理演示数据写入一个部署，并打印可直接放进演示文档的摘要。

用法::

    # 写入生产/测试部署的配置
    python scripts/seed_permission_demo.py --config /path/to/config.toml

    # 只刷新数据，不打印 Markdown
    python scripts/seed_permission_demo.py --config config.toml --quiet

    # 同时输出 JSON（供页面/脚本消费）
    python scripts/seed_permission_demo.py --config config.toml --json demo.json

脚本是**幂等**的：重复执行只会把演示用户/服务/角色校准到文档描述的状态，
不会重复创建。默认演示用户密码为 ``demo-pass-2026``，可用 ``--password`` 覆盖；
平台管理员 ``admin`` 的密码来自 ``AGENT_BASE_ADMIN_PASSWORD``（首次引导）或
``--admin-password``。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_base.config import Config  # noqa: E402
from agent_base.governance.service import Governance  # noqa: E402

from permission_demo_data import (  # noqa: E402
    DEMO_ADMIN_PASSWORD,
    DEMO_USER_PASSWORD,
    apply_service_update_demo,
    ensure_demo,
)


def _markdown(summary: dict) -> str:
    lines = ["# 权限治理演示数据", ""]
    lines += ["## 账号", "",
              "| 用户名 | 姓名 | 类型 | 归属域 | 角色 | 说明 |",
              "|---|---|---|---|---|---|"]
    for user in summary["users"]:
        lines.append(f"| `{user['username']}` | {user['display_name']} | {user['user_type']} | "
                     f"{user['domain']} | {', '.join(user['roles'])} | {user['note']} |")
    lines += ["", f"演示用户密码：`{summary['password']}`；平台管理员：`admin` / "
                  f"`{summary['admin']['password']}`。", ""]
    lines += ["## 服务与分组", "", "| 服务 | 归属域 | 分组 | 说明 |", "|---|---|---|---|"]
    for service in summary["services"]:
        lines.append(f"| `{service['name']}` | {service['domain']} | "
                     f"{'、'.join(service['groups']) or '未分组'} | {service['description']} |")
    lines += ["", "## 角色", "", "| 角色 | 权限 | 组开关 |", "|---|---|---|"]
    for role in summary["roles"]:
        lines.append(f"| {role['name']} | {', '.join(role['permissions'])} | "
                     f"{'、'.join(role['groups']) or '—'} |")
    lines += ["", "## 实际可见服务（根据当前授权实时计算）", "",
              "| 用户 | 可见服务 |", "|---|---|"]
    for username, names in summary["visibility"].items():
        lines.append(f"| `{username}` | {'、'.join(names) or '（无）'} |")
    lines += ["", "## 个人直授（只加不减）", ""]
    lines += [f"- `{item['user']}` → `{item['service']}`" for item in summary["direct"]] or ["- 无"]
    lines += ["", "## SSO 部门映射", ""]
    lines += [f"- `{item['department']}` → {item['role']}" for item in summary["idp_mappings"]] or ["- 无"]
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True,
                        help="agent-base 的 config.toml")
    parser.add_argument("--admin-password", default=None,
                        help="首次引导 admin 的密码；默认读 AGENT_BASE_ADMIN_PASSWORD")
    parser.add_argument("--password", default=DEMO_USER_PASSWORD,
                        help=f"演示用户初始密码（默认 {DEMO_USER_PASSWORD}）")
    parser.add_argument("--json", type=Path, default=None, help="把摘要写入 JSON 文件")
    parser.add_argument("--quiet", action="store_true", help="只打印一行结果")
    parser.add_argument("--apply-service-update", action="store_true",
                        help="额外执行「修改服务」演示：legacy-billing → billing-v2 并加入支付服务组")
    args = parser.parse_args(argv)

    config = Config.load(args.config)
    governance = Governance(config)
    admin_password = args.admin_password or os.environ.get("AGENT_BASE_ADMIN_PASSWORD") \
        or DEMO_ADMIN_PASSWORD
    bootstrap = governance.bootstrap(admin_password=admin_password)
    if not bootstrap.get("admin_created"):
        # 已存在 admin：不重置密码，只提示本次脚本使用的演示口令可能不同。
        pass
    try:
        summary = ensure_demo(governance, password=args.password)
    except ValueError as error:
        print(f"写入演示数据失败：{error}", file=sys.stderr)
        return 2
    update = apply_service_update_demo(governance) if args.apply_service_update else {"skipped": True,
                                                                                     "reason": "未指定 --apply-service-update"}
    summary["service_update_demo"] = update

    if args.json:
        args.json.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
                             encoding="utf-8")
    if args.quiet:
        print(json.dumps({"users": len(summary["users"]),
                          "services": len(summary["services"]),
                          "roles": len(summary["roles"]),
                          "groups": len(summary["groups"]),
                          "domains": len(summary["domains"])}, ensure_ascii=False))
    else:
        print(_markdown(summary))
        if bootstrap.get("admin_created"):
            print(f"\n已创建平台管理员 admin，密码：{admin_password}")
        else:
            print("\nadmin 已存在，未修改其密码。")
        if args.apply_service_update and not update.get("skipped"):
            print(f"服务修改演示：legacy-billing → {update['name']}（已加入支付服务组）")
        else:
            print("服务修改演示未执行（需要时加 --apply-service-update）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
