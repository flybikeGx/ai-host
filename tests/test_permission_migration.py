"""Legacy permission migration: dry-run, backup, dedupe, group grant expansion."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from agent_base.governance.service import Governance


def test_legacy_migration_is_dry_run_then_applies_safe_steps(config):
    gov = Governance(config)
    domain = gov.list_domains()[0]
    user = gov.create_user("legacy", password="pw", home_domain_id=domain["id"])
    gov.add_membership(user["id"], domain["id"])
    viewer = gov.store.get_role_by_name("viewer")
    gov.grant_role(user["id"], viewer["id"], domain_id=domain["id"])
    gov.grant_role(user["id"], viewer["id"], domain_id=domain["id"])  # duplicate active grant
    group = gov.create_group(domain["id"], "service", "legacy-group")
    service = gov.store.create_service(domain["id"], "legacy-service", group_ids=[group["id"]])
    gov.grant_permission(user["id"], "service.read", group_id=group["id"], effect="allow")
    gov.grant_permission(user["id"], "agent.run", domain_id=domain["id"], effect="deny")

    root = Path(__file__).resolve().parents[1]
    command = [sys.executable, str(root / "scripts" / "migrate_permission_legacy.py"),
               "--data", str(config.data)]
    environment = {**os.environ, "PYTHONPATH": str(root / "src")}
    dry = subprocess.run(command, capture_output=True, text=True, env=environment, timeout=60)
    assert dry.returncode == 0, dry.stderr
    report = json.loads(dry.stdout)
    assert report["before"]["duplicate_active_role_grants"] == 1
    assert report["before"]["legacy_group_direct_grants"] == 1
    assert report["before"]["deny_direct_grants"] == 1
    assert report["report"]["legacy_domain_role_grants"]

    applied = subprocess.run(command + ["--apply", "--migrate-group-direct", "--delete-deny"],
                             capture_output=True, text=True, env=environment, timeout=60)
    assert applied.returncode == 0, applied.stderr
    result = json.loads(applied.stdout)
    assert Path(result["backup"]).is_file()
    assert result["deduplicated"] == 1
    assert result["migrated_group_direct"] == 1
    assert result["deleted_deny"] == 1
    assert result["after"]["duplicate_active_role_grants"] == 0
    assert result["after"]["deny_direct_grants"] == 0
    assert gov.store.service_permission_names(user["id"])[service["id"]] == {"service.read"}
    assert len(gov.store.legacy_permission_report()["legacy_domain_role_grants"]) == 1
