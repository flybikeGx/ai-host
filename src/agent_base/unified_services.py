"""统一服务视图：把知识库、治理注册服务和托管部署收敛成只读卡片。

这是**增量**能力，不替换现有接口：

* 注册服务仍由 ``/api/v1/registry/services`` 管理，并按 ``ResourceAccess`` 收窄；
* 托管部署仍由 ``/api/services`` 管理；
* 本模块只做“当前身份可见什么”的只读聚合，供知识库页和共享服务页复用。

P0 先覆盖知识库 + 注册服务；托管部署继续由「共享服务」页原有区块展示，等
``deployment_groups`` 落地后再并入这里，避免提前改变现有部署权限。
"""
from __future__ import annotations

import os
import time

from fastapi import Depends, FastAPI

from .governance.registry import ServiceRegistry
from .identity import Identity, get_identity


KNOWLEDGE_TOOLS = [
    "knowledge_catalog",
    "knowledge_search",
    "knowledge_read",
    "knowledge_submit",
    "knowledge_submission_get",
    "knowledge_submission_list",
]


def unified_services_enabled() -> bool:
    return os.environ.get("AGENT_BASE_UNIFIED_SERVICES", "").strip().lower() in {
        "1", "true", "yes", "on"}


def _knowledge_card(config) -> dict:
    state = "unknown"
    try:
        from first_party.knowledge.backend.service import KnowledgeService
        state = KnowledgeService(config).status().get("state", "unknown")
    except Exception:
        pass
    return {
        "id": "knowledge",
        "type": "knowledge",
        "source": "package",
        "title": "项目知识库",
        "description": "项目知识的检索、投稿、审批与版本管理",
        "domain_id": None,
        "domain_name": None,
        "group_ids": [],
        "group_names": [],
        "tools": list(KNOWLEDGE_TOOLS),
        "status": state,
        "health": state == "healthy",
        "checked_at": None,
        "visibility_reason": "authenticated",
        "href": "/knowledge",
    }


def _visibility_reason(identity: Identity, service: dict) -> str:
    if identity.platform_admin or identity.is_bootstrap:
        return "admin"
    if service["id"] in (identity.service_permissions or {}):
        return "direct"
    groups = set(service.get("group_ids") or [])
    coverage = (identity.group_coverage or {}).get("service", frozenset())
    if groups & set(coverage):
        return "group"
    return "global"


def _registry_card(identity: Identity, service: dict, *,
                   group_names: dict[str, str], domain_names: dict[str, str]) -> dict:
    checks = service.get("checks") or []
    latest = checks[0] if checks else None
    group_ids = list(service.get("group_ids") or [])
    return {
        "id": service["id"],
        "type": "mcp",
        "source": "registry",
        "title": service["name"],
        "description": service.get("description") or "",
        "domain_id": service.get("domain_id"),
        "domain_name": domain_names.get(service.get("domain_id"), ""),
        "group_ids": group_ids,
        "group_names": [group_names.get(group_id, group_id) for group_id in group_ids],
        "tools": [tool["name"] if isinstance(tool, dict) else tool
                  for tool in service.get("tools") or []],
        "transport": service.get("transport"),
        "status": service.get("status") or "active",
        "health": (bool(latest["healthy"]) if latest is not None else None),
        "checked_at": latest.get("checked_at") if latest else None,
        "visibility_reason": _visibility_reason(identity, service),
        "href": None,
    }


def _deployment_cards(identity: Identity, config, governance,
                      group_names: dict[str, str], domain_names: dict[str, str]) -> list[dict]:
    """托管部署：只有管理员或服务组覆盖者可见；未分组部署默认仅管理员。"""
    from .service_store import ServiceStore
    coverage = set((identity.group_coverage or {}).get("service", frozenset()))
    admin = identity.platform_admin or identity.is_bootstrap
    cards = []
    for deployment in ServiceStore(config.data).deployments():
        group_ids = governance.store.deployment_group_ids(deployment["id"])
        if not admin and not (set(group_ids) & coverage):
            continue
        data = deployment.get("config") or {}
        state = deployment.get("observed_state") or deployment.get("desired_state") or "unknown"
        cards.append({
            "id": "deployment:" + deployment["id"],
            "type": "mcp",
            "source": "deployment",
            "title": data.get("title") or deployment["id"],
            "description": data.get("description") or f"{deployment['mode']} 部署",
            "domain_id": data.get("domain_id"),
            "domain_name": domain_names.get(data.get("domain_id"), ""),
            "group_ids": group_ids,
            "group_names": [group_names.get(group_id, group_id) for group_id in group_ids],
            "tools": list(data.get("tools") or []),
            "transport": deployment["mode"],
            "status": state,
            "health": state in {"healthy", "running"},
            "checked_at": deployment.get("observed_at"),
            "visibility_reason": "admin" if admin else "group",
            "href": None,
        })
    return cards


def register(app: FastAPI, config) -> None:
    if not unified_services_enabled():
        return

    @app.get("/api/v1/services/visible")
    def visible_services(exclude_sources: str = "", identity: Identity = Depends(get_identity)):
        if identity.user_type == "service":
            return {"enabled": True, "services": [], "counts": {"total": 0, "knowledge": 0, "mcp": 0},
                    "generated_at": time.time()}
        excluded = {item.strip() for item in exclude_sources.split(",") if item.strip()}
        governance = app.state.governance
        groups = {group["id"]: group["name"] for group in governance.list_groups()}
        domains = {domain["id"]: domain["name"] for domain in governance.list_domains()}
        cards = [_knowledge_card(config)]
        for service in ServiceRegistry(governance.store).visible(identity):
            cards.append(_registry_card(identity, service,
                                        group_names=groups, domain_names=domains))
        if "deployment" not in excluded:
            cards.extend(_deployment_cards(identity, config, governance, groups, domains))
        cards.sort(key=lambda card: (0 if card["type"] == "knowledge" else 1,
                                     card["title"].lower()))
        return {
            "enabled": True,
            "services": cards,
            "counts": {
                "total": len(cards),
                "knowledge": sum(card["type"] == "knowledge" for card in cards),
                "mcp": sum(card["type"] == "mcp" for card in cards),
            },
            "generated_at": time.time(),
        }
