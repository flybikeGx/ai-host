# 旧权限模型迁移

> 适用：从「域 + 组直授 + deny」旧模型升级到「全局角色 + 服务组开关 + 服务直授」。
> 基线：`docs/PermissionModelRedesign.md` §8。

## 1. 先 dry-run

```sh
python scripts/migrate_permission_legacy.py --data <data 目录>
```

输出四类残留：

- `legacy_domain_role_grants`：`user_roles.domain_id` 非空的旧域级授权；
- `legacy_group_role_grants`：`user_roles.group_id` 非空的旧组级授权；
- `legacy_group_direct_grants`：`user_permissions.group_id` 的旧直授；
- `duplicate_active_role_grants`、`deny_direct_grants`。

## 2. 人工判断域级授权

不要无脑把 `domain_id` 置 NULL。按 §8 逐条判断：

- 角色覆盖的组是否都在该域内；
- 角色是否含平台/管理权限；
- 若只是为了「本域可见」，优先改成服务组或成员关系，而不是扩大成全局角色。

脚本**不会**自动修改 `user_roles.domain_id`，只报告。

## 3. 可自动执行的部分

确认后：

```sh
python scripts/migrate_permission_legacy.py --data <data 目录> --apply \
  --migrate-group-direct --delete-deny
```

- 先备份 `control.sqlite`；
- 清理同一用户同一角色的重复 active 授权（保留最早一条）；
- 把组级 `user_permissions` allow 展开为组内服务的 `user_service_permissions`
  （原记录保留，避免丢失旧收窄语义）；
- `--delete-deny` 才删除 `effect='deny'`；默认不删。

## 4. 回归

```sh
python -m pytest -q tests/test_governance.py tests/test_admin_roles.py \
  tests/test_admin_grants.py tests/test_admin_direct.py tests/test_permissions_v2.py
```

## 5. 启动告警

`Governance` 启动时会检测上述残留并打一条 warning；看到告警说明迁移尚未完成。
