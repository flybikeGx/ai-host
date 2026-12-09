#!/usr/bin/env python
"""ADO 目录查询探路脚本（仅内网 Windows 运行一次）。

验证 ``AdoDirectory`` 的 ADO(``ADsDSOObject``) + Windows 集成认证能否取回
``displayName`` / ``sn`` / ``department``。前置：内网 Windows + ``pip install pywin32``。

用法：:

    python probe_ado.py --host china.huawei.com \\
        --base-dn "DC=china,DC=huawei,DC=com" --account t00123123
"""
import argparse
import os
import sys

if sys.platform != "win32":  # 防护：只在内网 Windows 上运行
    print("本脚本仅在内网 Windows 上运行（需要 pywin32 + ADO 集成认证）")
    raise SystemExit(1)

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "..", "..", "src"))

from agent_base.sso.directory import AdoDirectory, account_to_employee_id  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", required=True, help="AD 主机，如 china.huawei.com")
    ap.add_argument("--base-dn", required=True, help="如 DC=china,DC=huawei,DC=com")
    ap.add_argument("--account", required=True, help="域账号，如 t00123123")
    args = ap.parse_args()

    directory = AdoDirectory(args.host, args.base_dn)
    directory.connect()  # ADsDSOObject + 当前 Windows 用户集成认证，无账号密码
    try:
        emp = directory.lookup_by_account(args.account)          # sAMAccountName
        if emp is None:
            emp = directory.lookup_by_employee_id(               # sn（工号）
                account_to_employee_id(args.account))
        print("RESULT:", emp)
        return 0 if emp is not None else 2
    finally:
        directory.close()


if __name__ == "__main__":
    raise SystemExit(main())
