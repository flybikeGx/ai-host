"""Minimal third-party Streamable HTTP MCP server with SQLite persistence.

Demonstrates that an external package outside ``first_party/`` follows the exact
same ``mcp.yaml`` manifest, ``agent-base mcp install <path>`` lifecycle, loopback
control-token auth, browser Origin guard, and data-retention semantics.

It is also the reference for per-domain namespaces from a third party
(docs/McpNamespaceDesign.md §4): notes belong to a namespace; the platform's
Ed25519 v2 view grant is verified with the public key only, through the
self-contained SDK (``first_party/_shared/python/namespaces.py``, which a real
third-party package vendors); the namespace registry arrives by push on
``/namespaces/sync``.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sqlite3
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from mcp import types
from mcp.server import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

REPO_ROOT = Path(__file__).resolve().parents[3]
for entry in (REPO_ROOT / "src", REPO_ROOT):
    if entry.is_dir() and str(entry) not in sys.path:
        sys.path.insert(0, str(entry))

from first_party._shared.python import namespaces as sdk  # noqa: E402  (vendor this file)


class NoteStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = self.root / "echo-panel.sqlite"
        with sqlite3.connect(self.db) as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS notes(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                text TEXT NOT NULL,
                created REAL NOT NULL)""")
            if "namespace_id" not in {row[1] for row in conn.execute("PRAGMA table_info(notes)")}:
                conn.execute(f"ALTER TABLE notes ADD COLUMN namespace_id TEXT NOT NULL DEFAULT '{sdk.PLATFORM}'")

    def add(self, text: str, namespace: str = sdk.PLATFORM) -> dict:
        text = text.strip()
        if not text or len(text) > 500:
            raise ValueError("note text 必须是 1–500 字符")
        now = time.time()
        with sqlite3.connect(self.db) as conn:
            cursor = conn.execute("INSERT INTO notes(text, created, namespace_id) VALUES(?, ?, ?)",
                                  (text, now, namespace))
            note_id = cursor.lastrowid
        return {"id": note_id, "text": text, "created": now, "namespace_id": namespace}

    def list(self, limit: int = 20, namespaces: list[str] | None = None) -> list[dict]:
        limit = max(1, min(int(limit), 50))
        where, args = "", []
        if namespaces is not None:
            where = "WHERE namespace_id IN (" + ",".join("?" * len(namespaces)) + ")" if namespaces else "WHERE 0"
            args = list(namespaces)
        with sqlite3.connect(self.db) as conn:
            rows = conn.execute(
                f"SELECT id, text, created, namespace_id FROM notes {where} ORDER BY id DESC LIMIT ?",
                (*args, limit)).fetchall()
        return [{"id": row[0], "text": row[1], "created": row[2], "namespace_id": row[3]} for row in rows]

    def count(self) -> int:
        with sqlite3.connect(self.db) as conn:
            return int(conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0])


def _grant(control: str, header: str, enforcer: sdk.Enforcer) -> dict | None:
    """Caller identity and view; ``None`` when the credential is not accepted."""
    token = header.removeprefix("Bearer ")
    if secrets.compare_digest(token, control):
        return {"actor": "operator", "view": None}
    key_file = os.environ.get("AGENT_BASE_NAMESPACE_PUBLIC_KEY")
    if key_file and token.count(".") == 2 and not token.startswith("v1."):
        try:
            claims = sdk.verify_grant(token, Path(key_file).read_bytes(), audience="echo-panel")
        except (sdk.NamespaceDenied, OSError):
            return None
        return {"actor": claims["sub"].get("id"), "view": claims["view"]}
    if enforcer.enforcing:
        return None  # legacy grants carry no view
    try:
        from agent_base.mcp_runtime import verify_grant
        return {**verify_grant(control, token), "view": None}
    except (ImportError, ValueError):
        return None


def application(data: Path):
    store = NoteStore(data)
    token_file = store.root / "service-token"
    try:
        control = token_file.read_text(encoding="utf-8").strip()
    except OSError as error:
        raise SystemExit(f"缺少服务凭证 {token_file}：{error}") from error

    server = Server("echo-panel")
    manager = StreamableHTTPSessionManager(server, json_response=True, stateless=True)
    enforcer = sdk.Enforcer(on_shadow_deny=lambda event: print("namespace.shadow_deny",
                                                               json.dumps(event, ensure_ascii=False),
                                                               file=sys.stderr))
    platform = sdk.PlatformClient("echo-panel", control)

    @server.list_tools()
    async def list_tools():
        return [
            types.Tool(
                name="panel_echo",
                description="回显输入文本",
                inputSchema={"type": "object", "properties": {"text": {"type": "string"}},
                             "required": ["text"], "additionalProperties": False},
            ),
            types.Tool(
                name="panel_note_add",
                description="保存一条持久便签到命名空间（默认你所在的域）",
                inputSchema={"type": "object", "properties": {"text": {"type": "string"},
                                                              "namespace": {"type": "string"}},
                             "required": ["text"], "additionalProperties": False},
            ),
            types.Tool(
                name="panel_note_list",
                description="列出你可见命名空间里最近保存的便签",
                inputSchema={"type": "object", "properties": {"limit": {"type": "integer"}},
                             "additionalProperties": False},
            ),
        ]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict):
        try:
            caller = _grant(control, server.request_context.request.headers.get("authorization", ""),
                            enforcer) or {"view": {}}
            view = caller["view"]
            if name == "panel_echo":
                payload = {"echo": str(arguments["text"]), "package": "echo-panel"}
            elif name == "panel_note_add":
                namespace = arguments.get("namespace") or sdk.PLATFORM
                if view is not None:
                    try:
                        namespace = sdk.resolve(view, arguments.get("namespace"), registry=platform.registry())
                    except sdk.NamespaceDenied:
                        if enforcer.enforcing:
                            raise
                enforcer.require(view, namespace, "write", tool=name)
                payload = store.add(str(arguments["text"]), namespace)
            elif name == "panel_note_list":
                visible = sdk.visible(view) if view is not None and enforcer.enforcing else None
                payload = {"items": store.list(arguments.get("limit", 20), visible)}
            else:
                raise ValueError(f"未知工具：{name}")
            return [types.TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))]
        except Exception as error:
            return types.CallToolResult(
                isError=True,
                content=[types.TextContent(type="text", text=json.dumps({"error": str(error)}, ensure_ascii=False))],
            )

    @asynccontextmanager
    async def lifespan(app):
        async with manager.run():
            yield

    async def health(request):
        return JSONResponse({"ok": True, "pid": os.getpid(), "stats": {"notes": store.count()}})

    async def namespaces_sync(request):
        try:
            return JSONResponse(platform.accept(await request.json()))
        except (sdk.NamespaceDenied, ValueError) as error:
            return JSONResponse({"error": str(error)}, status_code=400)

    class Endpoint:
        async def __call__(self, scope, receive, send):
            await manager.handle_request(scope, receive, send)

    app = Starlette(routes=[Route("/health", health),
                            Route("/namespaces/sync", namespaces_sync, methods=["POST"]),
                            Route("/mcp", Endpoint(), methods=["GET", "POST", "DELETE"])],
                    lifespan=lifespan)

    class Guard:
        async def __call__(self, scope, receive, send):
            if scope["type"] == "http":
                request = Request(scope)
                if request.headers.get("origin"):
                    return await JSONResponse({"error": "MCP 不接受浏览器来源"}, status_code=403)(scope, receive, send)
                auth = request.headers.get("authorization", "")
                if request.url.path in ("/health", "/namespaces/sync"):
                    if not secrets.compare_digest(auth, "Bearer " + control):
                        return await JSONResponse({"error": "需要服务凭证"}, status_code=401)(scope, receive, send)
                elif _grant(control, auth, enforcer) is None:
                    return await JSONResponse({"error": "授权无效或已过期"}, status_code=401)(scope, receive, send)
            await app(scope, receive, send)

    return Guard()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--data", required=True)
    args = parser.parse_args()
    uvicorn.run(application(Path(args.data)), host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
