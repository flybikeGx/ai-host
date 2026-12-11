"""Local admin HTTP API and a small UI; the same queue as CLI/cron."""
from __future__ import annotations

import os
import threading
import asyncio
import json
import time
from pathlib import Path
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse, StreamingResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, StrictInt
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .mcp_server import public
from .scheduler import Scheduler
from . import chat_audit


class WorkInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    repo: str
    task: str | None = None
    ref: str | None = None
    model: str | None = None
    effort: str | None = None
    workspace_source: str | None = None
    timeout_seconds: float = Field(default=1800, gt=0, le=86400)
    cron: str | None = None
    timezone: str = "Asia/Shanghai"
    overlap: str = "skip"


class Activation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    payload: dict = Field(default_factory=dict)


class RepoInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    origin: str
    ref: str | None = None


class ChatInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: str = "admin"
    title: str | None = None
    model: str | None = None
    effort: str | None = None


class ModelSettingsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    api: Literal["openai-completions", "openai-responses"] = "openai-completions"
    base_url: str = Field(min_length=1, max_length=2048)
    model: str = Field(min_length=1, max_length=128)
    # None keeps the stored key, "" clears it; the key is never echoed back.
    api_key: str | None = Field(default=None, max_length=4096)
    context_window: int | None = Field(default=None, gt=0, le=10_000_000)
    max_tokens: int | None = Field(default=None, gt=0, le=10_000_000)


class ModelProbeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    api: Literal["openai-completions", "openai-responses"] | None = None
    base_url: str | None = Field(default=None, max_length=2048)
    api_key: str | None = Field(default=None, max_length=4096)


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str
    client_key: str


class ChatUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str | None = None
    archived: bool | None = None


class FeedbackInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    id: str = Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9-]+$")
    text: str = Field(min_length=1, max_length=2000)


class VisitInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    path: str = Field(default="", max_length=200)
    visitor_id: str = Field(default="", max_length=128)


class ScheduleInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_id: str
    title: str | None = Field(default=None, max_length=100)
    frequency: Literal["once", "daily", "weekly"] = "once"
    date: str | None = None
    time: str
    timezone: str = "Asia/Shanghai"
    weekdays: list[StrictInt] = Field(default_factory=list)
    task: str | None = Field(default=None, max_length=65536)
    model: str | None = None
    effort: str | None = None
    timeout_seconds: float = Field(default=1800, gt=0, le=86400)


def create_app(config, *, background=True):
    scheduler = Scheduler(config)
    from .repositories import Repositories
    repositories = Repositories(config)
    from .conversations import (Conversations, ConversationBusy, ChatError, ChatForbidden,
                                ChatInvalid, ChatQuota, StreamLimiter)
    conversations = Conversations(config)
    conversations.migrate_personal_routes()
    from .identity import Identity, get_page_identity, page_platform_admin
    from .schedules import Schedules
    schedules = Schedules(scheduler)
    from .dashboard import Dashboard
    dashboard = Dashboard(config, scheduler)
    token = os.environ.get("AGENT_BASE_WEB_TOKEN")

    @asynccontextmanager
    async def lifespan(app):
        thread = threading.Thread(target=scheduler.run, name="agent-scheduler", daemon=True)
        dashboard.scheduler_thread = thread if background else None
        if background:
            from .mcp_runtime import ensure_enabled_packages
            await asyncio.to_thread(ensure_enabled_packages, config)
            thread.start()
            dashboard.start()
        yield
        scheduler.stop_event.set()
        dashboard.stop()
        if background:
            thread.join(timeout=5)
        # Detached run supervisors continue; restarting HTTP does not replay them.

    app = FastAPI(title="Agent Base", lifespan=lifespan)
    app.state.chat_streams = StreamLimiter(config.per_user_max_streams)
    app.state.scheduler = scheduler
    app.state.dashboard = dashboard
    from first_party.knowledge.backend.web import register as register_knowledge
    register_knowledge(app, config)
    app.state.repositories = repositories
    from .governance.web import register as register_governance
    register_governance(app, config)
    from .unified_services import register as register_unified_services
    register_unified_services(app, config)
    conversations.governance_store = app.state.governance.store
    from .chat_migration import migrate_chat
    migrate_chat(repositories.store, app.state.governance.store)
    from .web_auth import register as register_browser_auth
    register_browser_auth(app, config)
    # The human file API reads governance identities, so it registers after the
    # browser session and governance surfaces it depends on.
    from first_party.file_hub.backend.web import register as register_filehub
    register_filehub(app, config)
    from .identity import register as register_identity
    register_identity(app, config)
    app.add_middleware(TrustedHostMiddleware,
                       allowed_hosts=config.web.get("allowed_hosts",
                                                    ["localhost", "127.0.0.1", "[::1]", "testserver"]))

    @app.middleware("http")
    async def origin_guard(request: Request, call_next):
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("origin")
            if request.headers.get("sec-fetch-site") == "cross-site" or (origin and origin != str(request.base_url).rstrip("/")):
                return JSONResponse({"detail": "cross-origin write rejected"}, status_code=403)
        return await call_next(request)

    @app.exception_handler(ValueError)
    async def invalid(request, error):
        return JSONResponse({"detail": str(error)}, status_code=400)

    @app.exception_handler(ConversationBusy)
    async def conversation_busy(request, error):
        return JSONResponse({"detail": str(error), "code": "conversation_busy"}, status_code=409)

    @app.exception_handler(ChatError)
    async def chat_error(request, error):
        return JSONResponse({"detail": error.detail, "code": error.code}, status_code=error.status)

    def chat_scope(identity: Identity, scope: str) -> bool:
        if scope not in {"own", "all"}:
            raise ChatInvalid("scope 只能是 own 或 all", code="invalid_scope")
        if scope == "all" and not (identity.platform_admin or identity.is_bootstrap):
            raise ChatForbidden("只有平台管理员可以使用只读范围", code="scope_denied")
        return scope == "all"

    def reject_service_chat(identity: Identity) -> None:
        if identity.user_type == "service":
            raise ChatForbidden("服务账号不能使用页面对话接口", code="service_account_forbidden")

    def default_chat(chat_id: str | None) -> bool:
        if chat_id is None:
            return False
        try:
            return conversations.get(chat_id)["target"] == "default"
        except ValueError:
            return False

    def require_chat(identity: Identity, permission: str, chat_id: str | None = None, *,
                     listing: bool = False) -> None:
        """Route permission gate. Default Agent conversations (and the list
        that holds them) are the members' chat entry and need only agent.read;
        ownership is still enforced afterwards by ``conversations.owned``."""
        reject_service_chat(identity)
        if identity.can(permission):
            return
        if identity.can("agent.read") and (listing or default_chat(chat_id)):
            return
        raise ChatForbidden(f"缺少权限：{permission}", code="permission_denied")

    def reject_write_scope(scope: str | None) -> None:
        # §5.1: write routes never accept scope; scope=all is a read-only bypass.
        if scope is None:
            return
        if scope == "all":
            raise ChatForbidden("写操作不接受只读范围", code="scope_denied")
        raise ChatInvalid("写操作不接受 scope 参数", code="invalid_scope")

    def default_domain_id():
        from .chat_migration import default_domain
        with app.state.governance.store.connection() as conn:
            row = default_domain(conn)
        return row[0] if row else None

    def scope_all_audit(identity: Identity, path: str, *, conversation_id=None, count=None, domain_id=None):
        # §10: every platform-admin scope=all read leaves one attributed audit row.
        chat_audit.write(
            app.state.governance.store, identity, "chat.scope_all", domain_id=domain_id,
            detail={"path": path, "conversation_id": conversation_id, "count": count})

    def chat_domain(chat_id: str):
        return conversations.get(chat_id).get("domain_id")

    from .service_web import register as register_services
    register_services(app, config)
    from .mcp_discovery import register as register_mcp_discovery
    register_mcp_discovery(app, config)
    static = Path(__file__).parent / "static" / "chat"
    # Package manifests own page routes and navigation; the SPA reads the same
    # data from /api/mcp/packages so hiding a package is server-enforced.
    from .mcp_web import register as register_mcp_packages
    register_mcp_packages(app, config, static=static)
    from .namespaces import register as register_namespaces
    register_namespaces(app, config)
    if (static / "assets").is_dir():
        app.mount("/chat/assets", StaticFiles(directory=static / "assets"), name="chat-assets")

    @app.get("/chat", response_class=HTMLResponse)
    @app.get("/cron", response_class=HTMLResponse)
    @app.get("/dashboard", response_class=HTMLResponse)
    @app.get("/services", response_class=HTMLResponse)
    @app.get("/login", response_class=HTMLResponse)
    def chat_page():
        if not (static / "index.html").is_file():
            raise HTTPException(503, "请先在 frontend 目录执行 npm ci && npm run build")
        return FileResponse(static / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/api/chat/targets")
    def chat_targets(identity: Identity = Depends(get_page_identity)):
        reject_service_chat(identity)
        resource_grant = any("agent.read" in names
                             for names in (identity.group_permissions or {}).values())
        if not identity.can("agent.read") and not resource_grant:
            raise ChatForbidden("缺少权限：agent.read", code="permission_denied")
        return conversations.targets(identity, default_domain_id=default_domain_id())

    @app.get("/api/dashboard", dependencies=[Depends(page_platform_admin)])
    def dashboard_snapshot():
        return dashboard.snapshot()

    @app.post("/api/feedback", status_code=201)
    def submit_feedback(body: FeedbackInput, identity: Identity = Depends(get_page_identity)):
        if identity.user_type == "service":
            raise ChatForbidden("服务账号不能提交网页反馈", code="service_account_forbidden")
        if not scheduler.store.save_feedback(body.id, body.text, user_id=identity.user_id,
                                             username=identity.username or ("本机引导" if identity.is_bootstrap else None)):
            raise HTTPException(409, "提交编号已用于其他反馈")
        return {"id": body.id}

    @app.get("/api/feedback", dependencies=[Depends(page_platform_admin)])
    def list_feedback(limit: int = Query(50, ge=1, le=200)):
        return scheduler.store.list_feedback(limit)

    @app.get("/api/activity", dependencies=[Depends(page_platform_admin)])
    def activity(days: int = Query(30, ge=7, le=90)):
        from .activity import activity_snapshot
        return activity_snapshot(scheduler.store, app.state.governance.store, days=days)

    @app.post("/api/activity/visit", status_code=201)
    def record_visit(body: VisitInput, identity: Identity = Depends(get_page_identity)):
        # Every authenticated page surface records a visit so activity counts
        # all users, not just platform admins; the client visitor_id stays anonymous.
        scheduler.store.record_page_view(path=body.path, user_id=identity.user_id,
                                         domain_id=identity.current_domain, visitor_id=body.visitor_id)
        return {"ok": True}

    from .user_models import UserModels
    user_models = UserModels(config)

    def model_owner(identity: Identity) -> str:
        if identity.user_type == "service":
            raise ChatForbidden("服务账号不能设置个人模型端点", code="service_account_forbidden")
        if not identity.user_id:
            raise ChatInvalid("请先登录账号再设置个人模型端点", code="login_required")
        return identity.user_id

    def audit_model_settings(identity: Identity, action: str, detail: dict) -> None:
        # Personal settings are not chat actions (§10 shapes stay frozen); the
        # key itself is never part of the detail.
        try:
            app.state.governance.store.audit(domain_id=identity.current_domain, user_id=identity.user_id,
                                             trace_id=None, level="user", action=action,
                                             detail={**detail, "mode": identity.mode})
        except Exception:
            import logging
            logging.exception("model settings audit failed")

    @app.get("/api/me/model-settings")
    def model_settings(identity: Identity = Depends(get_page_identity)):
        return user_models.public(model_owner(identity))

    @app.put("/api/me/model-settings")
    def model_settings_save(body: ModelSettingsInput, identity: Identity = Depends(get_page_identity)):
        user_id = model_owner(identity)
        result = user_models.save(user_id, **body.model_dump())
        audit_model_settings(identity, "model_settings.save",
                             {"enabled": result["enabled"], "api": result["api"], "base_url": result["base_url"],
                              "model": result["model"], "has_api_key": result["has_api_key"]})
        return result

    @app.delete("/api/me/model-settings")
    def model_settings_delete(identity: Identity = Depends(get_page_identity)):
        user_id = model_owner(identity)
        result = user_models.delete(user_id)
        audit_model_settings(identity, "model_settings.delete", {})
        return result

    @app.post("/api/me/model-settings/models")
    async def model_settings_probe(body: ModelProbeInput, identity: Identity = Depends(get_page_identity)):
        user_id = model_owner(identity)
        return await asyncio.to_thread(user_models.probe, user_id, **body.model_dump())

    @app.get("/api/me/model-settings/bridge-script")
    def model_settings_bridge_script(identity: Identity = Depends(get_page_identity)):
        path = Path(__file__).with_name("local_model_bridge.py")
        return FileResponse(path, media_type="text/x-python", filename="local_model_bridge.py")

    @app.get("/api/conversations")
    def chat_list(archived: bool = False, domain_id: str | None = None, scope: str = "own",
                  identity: Identity = Depends(get_page_identity)):
        require_chat(identity, "task.read", listing=True)
        scope_all = chat_scope(identity, scope)
        if domain_id is not None and domain_id not in identity.domains:
            raise ChatForbidden("域不可用或未加入", code="domain_forbidden")
        result = conversations.list(archived=archived, identity=identity, domain_id=domain_id,
                                    scope_all=scope_all, default_domain_id=default_domain_id())
        if scope_all:
            scope_all_audit(identity, "/api/conversations", count=len(result), domain_id=domain_id)
        return result

    @app.post("/api/conversations", status_code=201)
    def chat_create(body: ChatInput, scope: str | None = None,
                    identity: Identity = Depends(get_page_identity)):
        reject_service_chat(identity)
        reject_write_scope(scope)
        result = conversations.create(identity=identity, default_domain_id=default_domain_id(),
                                      **body.model_dump())
        runtime = result["spec"]["runtime"]
        chat_audit.write(
            app.state.governance.store, identity, "chat.create", domain_id=result.get("domain_id"),
            detail={"conversation_id": result["id"], "target": result["target"],
                    "target_kind": result["target"] if result["target"] in ("admin", "default") else "repo",
                    "title_auto": bool(result["spec"].get("auto_title")),
                    "model": runtime.get("model"), "effort": runtime.get("effort")})
        return result

    @app.get("/api/conversations/{chat_id}")
    def chat_get(chat_id: str, scope: str = "own", identity: Identity = Depends(get_page_identity)):
        require_chat(identity, "task.read", chat_id)
        scope_all = chat_scope(identity, scope)
        result = conversations.snapshot(chat_id, identity, scope_all=scope_all)
        if scope_all:
            scope_all_audit(identity, "/api/conversations/{id}", conversation_id=chat_id,
                            domain_id=result["conversation"].get("domain_id"))
        return result

    @app.get("/api/conversations/{chat_id}/files")
    def chat_files(chat_id: str, scope: str = "own", identity: Identity = Depends(get_page_identity)):
        require_chat(identity, "file.read")
        scope_all = chat_scope(identity, scope)
        row = conversations.owned(chat_id, identity, scope_all=scope_all)
        if scope_all:
            scope_all_audit(identity, "/api/conversations/{id}/files", conversation_id=chat_id,
                            domain_id=row.get("domain_id"))
        return conversations.files(chat_id, identity, scope_all=scope_all)

    @app.get("/api/conversations/{chat_id}/download")
    def chat_download(chat_id: str, path: str, scope: str = "own",
                      identity: Identity = Depends(get_page_identity)):
        require_chat(identity, "file.read")
        scope_all = chat_scope(identity, scope)
        row = conversations.owned(chat_id, identity, scope_all=scope_all)
        if scope_all:
            scope_all_audit(identity, "/api/conversations/{id}/download", conversation_id=chat_id,
                            domain_id=row.get("domain_id"))
        file = conversations.artifact(chat_id, path, identity, scope_all=scope_all)
        chat_audit.write(
            app.state.governance.store, identity, "chat.download", domain_id=row.get("domain_id"),
            detail={"conversation_id": chat_id, "path": path, "size": file.stat().st_size})
        return FileResponse(file, filename=file.name, media_type="application/octet-stream")

    @app.patch("/api/conversations/{chat_id}")
    def chat_update(chat_id: str, body: ChatUpdate, scope: str | None = None,
                    identity: Identity = Depends(get_page_identity)):
        require_chat(identity, "task.write", chat_id)
        reject_write_scope(scope)
        changes = body.model_dump(exclude_unset=True)
        result = conversations.rename(chat_id, identity=identity, **changes)
        # §10: titles are never recorded, only which fields changed.
        if "title" in changes:
            chat_audit.write(
                app.state.governance.store, identity, "chat.rename",
                domain_id=result.get("domain_id"),
                detail={"conversation_id": chat_id, "fields": ["title"]})
        if "archived" in changes:
            chat_audit.write(
                app.state.governance.store, identity, "chat.archive",
                domain_id=result.get("domain_id"),
                detail={"conversation_id": chat_id, "archived": bool(changes["archived"])})
        return result

    @app.post("/api/conversations/{chat_id}/messages", status_code=202)
    def chat_send(chat_id: str, body: ChatMessage, scope: str | None = None,
                  identity: Identity = Depends(get_page_identity)):
        require_chat(identity, "task.write", chat_id)
        reject_write_scope(scope)
        result = conversations.send(chat_id, body.text, body.client_key, identity=identity,
                                    default_domain_id=default_domain_id())
        if not result.get("duplicate"):
            chat_audit.write(
                app.state.governance.store, identity, "chat.send",
                domain_id=chat_domain(chat_id), trace_id=result["id"],
                detail={"conversation_id": chat_id, "turn_id": result["id"]})
        return result

    @app.post("/api/conversations/{chat_id}/stop")
    def chat_stop(chat_id: str, scope: str | None = None,
                  identity: Identity = Depends(get_page_identity)):
        require_chat(identity, "agent.cancel", chat_id)
        reject_write_scope(scope)
        result = conversations.cancel(chat_id, identity=identity)
        chat_audit.write(
            app.state.governance.store, identity, "chat.stop",
            domain_id=chat_domain(chat_id), trace_id=result.get("turn_id"),
            detail={"conversation_id": chat_id, "turn_id": result.get("turn_id"),
                    "requested": bool(result.get("requested"))})
        return result

    @app.get("/api/conversations/{chat_id}/events")
    async def chat_events(chat_id: str, request: Request, after: int = 0, once: bool = False,
                          scope: str = "own", identity: Identity = Depends(get_page_identity)):
        require_chat(identity, "task.read", chat_id)
        default_target = default_chat(chat_id)
        scope_all = chat_scope(identity, scope)
        row = conversations.owned(chat_id, identity, scope_all=scope_all)
        if scope_all:
            scope_all_audit(identity, "/api/conversations/{id}/events", conversation_id=chat_id,
                            domain_id=row.get("domain_id"))
        try:
            cursor = max(0, after, int(request.headers.get("last-event-id", "0")))
        except ValueError:
            raise HTTPException(400, "事件游标无效")
        stream_key = identity.user_id or "anonymous"
        if not app.state.chat_streams.acquire(stream_key):
            raise ChatQuota("同时打开的对话流已达上限", code="user_stream_quota")

        def revoked() -> bool:
            # §6.3: once the stream is open, a disabled user / removed domain /
            # revoked permission / scope loss must end it within 30 seconds.
            try:
                fresh = app.state.identity_resolver.resolve_page(request)
            except Exception:
                return True
            return (fresh is None or fresh.user_id != identity.user_id
                    or fresh.current_domain != identity.current_domain
                    or not (fresh.can("task.read") or (default_target and fresh.can("agent.read")))
                    or (scope_all and not (fresh.platform_admin or fresh.is_bootstrap)))

        async def stream():
            nonlocal cursor
            try:
                idle = 0
                checked = time.monotonic()
                while not await request.is_disconnected():
                    if time.monotonic() - checked >= 2:
                        checked = time.monotonic()
                        if await asyncio.to_thread(revoked):
                            yield 'event: error\ndata: {"code": "unauthorized"}\n\n'
                            return
                    batch = await asyncio.to_thread(conversations.events, chat_id, cursor, identity, scope_all=scope_all)
                    for event in batch:
                        cursor = event["seq"]
                        yield f"id: {cursor}\nevent: update\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
                    if once:
                        if len(batch) == 200:
                            continue
                        break
                    if not batch:
                        idle += 1
                        if idle % 40 == 0:
                            await asyncio.to_thread(conversations.reconcile)
                            yield ": keepalive\n\n"
                        await asyncio.sleep(0.25)
                    else:
                        idle = 0
            finally:
                app.state.chat_streams.release(stream_key)
        return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.get("/api/repos", dependencies=[Depends(page_platform_admin)])
    def repos():
        return repositories.list()

    @app.post("/api/repos/install", dependencies=[Depends(page_platform_admin)], status_code=201)
    def install_repo(body: RepoInput, request: Request):
        from .chat_migration import default_domain
        # Keep existing repos authorization; resolve page identity only when
        # supplied. CLI/shared-token callers retain the default-domain fallback.
        domain_id = None
        if request.cookies.get("agent_base_session") or (
            request.headers.get("authorization") and
            request.headers.get("authorization") != "Bearer " + (token or "")
        ):
            identity = app.state.identity_resolver.resolve(request, page=True)
            domain_id = identity.current_domain
        if domain_id is None:
            with app.state.governance.store.connection() as conn:
                domain = default_domain(conn)
                domain_id = domain[0] if domain else None
        return repositories.install(body.origin, body.ref, domain_id=domain_id)

    @app.put("/api/repos/{repo_id}/domain", dependencies=[Depends(page_platform_admin)])
    def set_repo_domain(repo_id: str, body: dict = Body(...)):
        """Move a repository Agent to another domain (platform administrators)."""
        value = body.get("domain") if isinstance(body, dict) else None
        if not isinstance(value, str) or not value:
            raise HTTPException(400, "需要 domain（域 id 或 code）")
        store = app.state.governance.store
        domain = next((item for item in store.list_domains() if value in (item["id"], item["code"])), None)
        if domain is None:
            raise HTTPException(404, "域不存在")
        try:
            changed = repositories.set_domain(repo_id, domain["id"])
        except ValueError as error:
            raise HTTPException(404, str(error)) from None
        return {"repo_id": repo_id, "domain_id": domain["id"], "domain": domain["code"], "installations": changed}

    @app.post("/api/repos/{installation_id}/start", dependencies=[Depends(page_platform_admin)])
    def start_repo(installation_id: str):
        return repositories.start(installation_id)

    @app.post("/api/repos/{installation_id}/stop", dependencies=[Depends(page_platform_admin)])
    def stop_repo(installation_id: str):
        return repositories.stop(installation_id)

    @app.get("/api/repos/{installation_id}", dependencies=[Depends(page_platform_admin)])
    def repo(installation_id: str):
        item = repositories.get(installation_id)
        return {**item, "health": repositories.health(item)}

    @app.get("/")
    def home():
        return RedirectResponse('/dashboard', status_code=307)

    @app.get("/workbench")
    def legacy_workbench():
        # The old all-in-one page was replaced by dashboard, schedules and services.
        return RedirectResponse('/dashboard', status_code=307)

    @app.get("/api/works", dependencies=[Depends(page_platform_admin)])
    def works():
        return scheduler.works()

    @app.post("/api/works", dependencies=[Depends(page_platform_admin)], status_code=201)
    def register(body: WorkInput):
        return scheduler.register(**body.model_dump())

    @app.post("/api/works/{name}/trigger", dependencies=[Depends(page_platform_admin)], status_code=202)
    def trigger(name: str, body: Activation, idempotency_key: str | None = Header(default=None)):
        return scheduler.trigger(name, source="web", key=idempotency_key, payload=body.payload)

    @app.post("/api/works/{name}/pause", dependencies=[Depends(page_platform_admin)])
    def pause(name: str):
        return scheduler.enable(name, False)

    @app.post("/api/works/{name}/resume", dependencies=[Depends(page_platform_admin)])
    def resume(name: str):
        return scheduler.enable(name, True)

    @app.get("/api/schedules/catalog", dependencies=[Depends(page_platform_admin)])
    def schedule_catalog():
        return schedules.catalog()

    @app.get("/api/schedules", dependencies=[Depends(page_platform_admin)])
    def schedule_list():
        return schedules.list()

    @app.post("/api/schedules/preview", dependencies=[Depends(page_platform_admin)])
    def schedule_preview(body: ScheduleInput):
        return schedules.preview(body.model_dump())

    @app.post("/api/schedules", dependencies=[Depends(page_platform_admin)], status_code=201)
    def schedule_create(body: ScheduleInput):
        return schedules.create(body.model_dump())

    @app.post("/api/schedules/{name}/pause", dependencies=[Depends(page_platform_admin)])
    def schedule_pause(name: str):
        return schedules.enable(name, False)

    @app.post("/api/schedules/{name}/resume", dependencies=[Depends(page_platform_admin)])
    def schedule_resume(name: str):
        return schedules.enable(name, True)

    @app.get("/api/schedules/{name}/runs", dependencies=[Depends(page_platform_admin)])
    def schedule_runs(name: str):
        return schedules.runs(name)

    @app.get("/api/works/{name}/triggers", dependencies=[Depends(page_platform_admin)])
    def triggers(name: str):
        return scheduler.triggers(name)

    @app.get("/api/runs", dependencies=[Depends(page_platform_admin)])
    def runs():
        return [public(job) for job in scheduler.service.list(100)]

    @app.get("/api/runs/{run_id}", dependencies=[Depends(page_platform_admin)])
    def run(run_id: str):
        return public(scheduler.service.get(run_id))

    @app.get("/api/runs/{run_id}/events", dependencies=[Depends(page_platform_admin)])
    def events(run_id: str, after: int = 0):
        return scheduler.store.events(run_id, after)

    @app.get("/api/runs/{run_id}/report", dependencies=[Depends(page_platform_admin)])
    def report(run_id: str):
        job = scheduler.service.get(run_id)
        from .reports import write_run_report
        path = write_run_report(job)
        if path is None:
            raise HTTPException(409, "只有已结束的仓库任务有执行报告；对话和仅安装不生成报告")
        return json.loads(path.read_text(encoding="utf-8"))

    @app.post("/api/runs/{run_id}/cancel", dependencies=[Depends(page_platform_admin)])
    def cancel(run_id: str):
        return public(scheduler.service.cancel(run_id))

    return app
