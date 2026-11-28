"""导出并清理 v1 权限模型之前的 deny 直授记录（默认 dry-run）。

v1 起权限只做并集，``user_permissions.effect='deny'`` 不再参与求值。这些行留着
只会让审计/排查误以为“拒绝”仍生效，因此提供一次性的导出 + 清理入口。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from agent_base.governance.store import ControlStore  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="导出/清理 v1 之前的 deny 直授")
    parser.add_argument("--data", help="数据根目录（包含 control.sqlite）；默认 AGENT_BASE_DATA 或 ./data")
    parser.add_argument("--apply", action="store_true", help="确认后删除这些 deny 行")
    args = parser.parse_args(argv)

    root = Path(args.data or os.environ.get("AGENT_BASE_DATA", "data"))
    store = ControlStore(root)
    rows = store.legacy_deny_grants()
    print(json.dumps({"control_sqlite": str(store.db), "count": len(rows),
                      "deny_rows": rows}, ensure_ascii=False, indent=2))
    if args.apply and rows:
        with store.connection() as conn:
            conn.execute("DELETE FROM user_permissions WHERE is_active=1 AND effect='deny'")
        print(f"deleted {len(rows)} deny rows")
    elif rows:
        print("dry-run: 加 --apply 才会删除")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
