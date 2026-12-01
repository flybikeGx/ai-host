"""旧权限模型残留的 dry-run / 迁移工具（默认不修改数据）。

处理项：
- 清理同一用户同一角色的重复 active 授权（保留最早一条）；
- 把 ``user_permissions`` 的组级 allow 展开为组内每个服务的
  ``user_service_permissions``（原记录保留，避免意外丢失旧收窄语义）；
- 可选删除 ``effect='deny'`` 行（v1 起不再参与求值，删除前必须人工确认）；
- 报告 domain-scoped / group-scoped 旧授权，供人工按
  ``docs/PermissionModelRedesign.md`` §8 决策；不会自动把 domain_id 置 NULL。

用法：
  python scripts/migrate_permission_legacy.py --data data
  python scripts/migrate_permission_legacy.py --data data --apply \
      --migrate-group-direct --delete-deny
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_base.governance.store import ControlStore, SERVICE_GROUP_PERMISSIONS  # noqa: E402


def _backup(store: ControlStore) -> Path:
    target = store.db.with_name(store.db.name + f".permission-migration.{int(time.time())}.bak")
    with sqlite3.connect(store.db) as source, sqlite3.connect(target) as destination:
        source.backup(destination)
    return target


def _deduplicate(store: ControlStore) -> int:
    removed = 0
    with store.connection() as conn:
        groups = conn.execute(
            "SELECT user_id, role_id, COUNT(*) FROM user_roles"
            " WHERE is_active=1 GROUP BY user_id, role_id HAVING COUNT(*) > 1").fetchall()
        for user_id, role_id, _count in groups:
            rows = conn.execute(
                "SELECT id FROM user_roles WHERE user_id=? AND role_id=? AND is_active=1"
                " ORDER BY granted_at, id", (user_id, role_id)).fetchall()
            for row in rows[1:]:
                conn.execute("UPDATE user_roles SET is_active=0 WHERE id=?", (row[0],))
                removed += 1
    return removed


def _migrate_group_direct(store: ControlStore) -> int:
    """把旧 user_permissions(group_id) 展开到组内服务；原行保留。"""
    added = 0
    now = time.time()
    with store.connection() as conn:
        rows = conn.execute(
            "SELECT up.user_id, p.name, up.group_id FROM user_permissions up"
            " JOIN permissions p ON p.id=up.permission_id"
            " WHERE up.is_active=1 AND up.effect='allow' AND up.group_id IS NOT NULL").fetchall()
        for user_id, permission, group_id in rows:
            if permission not in SERVICE_GROUP_PERMISSIONS:
                continue
            services = conn.execute(
                "SELECT service_id FROM service_groups WHERE group_id=?", (group_id,)).fetchall()
            permission_id = conn.execute(
                "SELECT id FROM permissions WHERE name=?", (permission,)).fetchone()
            if permission_id is None:
                continue
            for (service_id,) in services:
                cursor = conn.execute(
                    "INSERT OR IGNORE INTO user_service_permissions"
                    "(user_id,service_id,permission_id,granted_by,granted_at)"
                    " VALUES(?,?,?,?,?)",
                    (user_id, service_id, permission_id[0], "legacy-migration", now))
                added += max(0, cursor.rowcount)
    return added


def _delete_deny(store: ControlStore) -> int:
    with store.connection() as conn:
        cursor = conn.execute("DELETE FROM user_permissions WHERE is_active=1 AND effect='deny'")
        return max(0, cursor.rowcount)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="旧权限模型残留的 dry-run / 迁移")
    parser.add_argument("--data", help="数据根目录（包含 control.sqlite）；默认 AGENT_BASE_DATA 或 ./data")
    parser.add_argument("--apply", action="store_true", help="确认写入；默认只输出报告")
    parser.add_argument("--migrate-group-direct", action="store_true",
                        help="把组级 user_permissions allow 展开为服务直授")
    parser.add_argument("--delete-deny", action="store_true",
                        help="删除 effect='deny' 行（不再参与求值；删除前请人工核对）")
    args = parser.parse_args(argv)

    root = Path(args.data or os.environ.get("AGENT_BASE_DATA", "data"))
    store = ControlStore(root)
    before = store.legacy_permission_report()
    result = {
        "control_sqlite": str(store.db),
        "apply": bool(args.apply),
        "before": {key: len(value) for key, value in before.items()},
        "report": before,
    }
    if args.apply:
        result["backup"] = str(_backup(store))
        result["deduplicated"] = _deduplicate(store)
        if args.migrate_group_direct:
            result["migrated_group_direct"] = _migrate_group_direct(store)
        if args.delete_deny:
            result["deleted_deny"] = _delete_deny(store)
        result["after"] = {key: len(value) for key, value in store.legacy_permission_report().items()}
    else:
        result["hint"] = "dry-run；确认报告后加 --apply（可配合 --migrate-group-direct --delete-deny）"
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
