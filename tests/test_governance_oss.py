"""治理层：企业内网账号（OIDC 统一登录）身份映射与首次自动建号（I-4）验证。

覆盖：OIDC 身份（工号/部门/区域）→ 首次自动建号（低权 viewer）→ 二次登录复用
同一工号 → 签发 JWT → 审计；密码只经 OIDC 授权服务端校验，平台不经手密码。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from agent_base.config import Config
from agent_base.governance.service import Governance

FAKE = Path(__file__).parent / "fixtures" / "fake_dsh.py"


def _oss_config(tmp_path, fragment: str) -> Config:
    file = tmp_path / "config.toml"
    file.write_text('[storage]\nroot="data"\n[queue]\nmax_concurrent=2\n[runtime]\nengine="dsh"\ncommand='
                    + json.dumps([sys.executable, str(FAKE)])
                    + '\nmodel="fixture-model"\n[oss]\n' + fragment, encoding="utf-8")
    return Config.load(file)


def test_identity_first_time_auto_provision(config):
    """首次 OIDC 身份自动建号：低权 viewer（域内），显示名取登录ID（工号）。"""
    gov = Governance(config)
    session = gov.login_with_identity({"w3account": "w000001",
                                       "department": "平台部/基础设施", "region": "y"})
    user = session["user"]
    assert user["huawei_w3account"] == "w000001"
    assert user["display_name"] == "w000001"
    assert user["home_domain_id"]
    roles = gov.store.list_user_roles(user["id"])
    assert any(role["role_name"] == "viewer" for role in roles)
    # 域内只读：无用户/角色管理权限
    assert "user.manage" not in gov.effective_permissions(user["id"], user["home_domain_id"])
    assert "agent.read" in gov.effective_permissions(user["id"], user["home_domain_id"])


def test_identity_second_login_reuses_account(config):
    """同一工号二次登录复用已有账号，不重复建号。"""
    gov = Governance(config)
    first = gov.login_with_identity({"w3account": "w000002",
                                     "department": "研发部/Agent 平台", "region": "g"})
    second = gov.login_with_identity({"w3account": "w000002",
                                      "department": "研发部/Agent 平台", "region": "g"})
    assert second["user"]["id"] == first["user"]["id"]
    assert gov.store.get_user_by_w3account("w000002")["id"] == first["user"]["id"]


def test_identity_login_replaces_department_display_name(config):
    """旧账号用部门作显示名时，登录纠正为工号（身份里没有 name，回落工号）。"""
    gov = Governance(config)
    first = gov.login_with_identity({"w3account": "w000004",
                                     "department": "研发部/Agent 平台", "region": "g"})
    user_id = first["user"]["id"]
    # 模拟旧逻辑遗留：显示名曾被写成部门
    gov.store.update_user(user_id, display_name="研发部/Agent 平台")
    assert gov.store.get_user(user_id)["display_name"] == "研发部/Agent 平台"
    second = gov.login_with_identity({"w3account": "w000004",
                                      "department": "研发部/Agent 平台", "region": "g"})
    assert second["user"]["display_name"] == "w000004"


def test_identity_login_uses_name_as_display_name(config):
    """身份带 name 时显示名用姓名；后续登录没有 name 也不会覆盖。"""
    gov = Governance(config)
    first = gov.login_with_identity({"w3account": "w000005", "department": "平台部",
                                     "name": "王伟", "region": "y"})
    assert first["user"]["display_name"] == "王伟"
    second = gov.login_with_identity({"w3account": "w000005", "department": "平台部",
                                      "region": "y"})
    assert second["user"]["display_name"] == "王伟"


def test_identity_login_audits_oidc(config):
    """OIDC 身份登录写入 auth.oidc_login 审计。"""
    gov = Governance(config)
    session = gov.login_with_identity({"w3account": "w000003",
                                       "department": "安全部/合规", "region": "b"})
    audit = [item for item in gov.store.list_audit(user_id=session["user"]["id"])
             if item["action"] == "auth.oidc_login"]
    assert audit and audit[0]["detail"]["w3account"] == "w000003"


def test_config_parses_oss_oidc_fields(tmp_path):
    """[oss] 现在只描述 OIDC 授权服务端（endpoint/client_id/client_secret/redirect_uri）。"""
    config = _oss_config(tmp_path, 'endpoint="https://idaas.example.com/"\n'
                                   'client_id="agent-base"\nclient_secret="secret"\n'
                                   'redirect_uri="https://agentbase.example.com/api/auth/oss/browser/callback"\n')
    assert config.oss == {"endpoint": "https://idaas.example.com",
                          "client_id": "agent-base",
                          "client_secret": "secret",
                          "redirect_uri": "https://agentbase.example.com/api/auth/oss/browser/callback"}


def test_config_oss_minimal_defaults(tmp_path):
    config = _oss_config(tmp_path, 'endpoint="http://oss.example.com"\n')
    assert config.oss == {"endpoint": "http://oss.example.com"}


@pytest.mark.parametrize("field", [
    'get_user_detail_path="/codeAgentPro/auth/internal/getUserDetail"',
    'oidc_endpoint="https://idaas.example.com"',
])
def test_config_oss_rejects_removed_codeagent_fields(tmp_path, field):
    """CodeAgent CLI 回查字段已删除，配置直接报错而不是静默忽略。"""
    with pytest.raises(ValueError, match="不支持的字段"):
        _oss_config(tmp_path, 'endpoint="http://oss.example.com"\n' + field + "\n")
