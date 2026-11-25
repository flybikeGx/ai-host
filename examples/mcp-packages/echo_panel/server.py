"""Minimal third-party Streamable HTTP MCP server with SQLite persistence.

Demonstrates that an external package outside ``first_party/`` follows the exact
same ``mcp.yaml`` manifest, ``agent-base mcp install <path>`` lifecycle, loopback
control-token auth, browser Origin guard, and data-retention semantics.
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
if (REPO_ROOT / "src").is_dir() and str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))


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

    def add(self, text: str) -> dict:
        text = text.strip()
        if not text or len(text) > 500:
            raise ValueError("note text 必须是 1–500 字符")
        now = time.time()
        with sqlite3.connect(self.db) as conn:
            cursor = conn.execute("INSERT INTO notes(text, created) VALUES(?, ?)", (text, now))
            note_id = cursor.lastrowid
        return {"id": note_id, "text": text, "created": now}

    def list(self, limit: int = 20) -> list[dict]:
        limit = max(1, min(int(limit), 50))
        with sqlite3.connect(self.db) as conn:
            rows = conn.execute(
                "SELECT id, text, created FROM notes ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [{"id": row[0], "text": row[1], "created": row[2]} for row in rows]

    def count(self) -> int:
        with sqlite3.connect(self.db) as conn:
            return int(conn.execute("SELECT COUNT(*) FROM notes").fetchone()[0])


def _verify_bearer(control: str, header: str) -> bool:
    token = header.removeprefix("Bearer ")
    if secrets.compare_digest(token, control):
        return True
    try:
        from agent_base.mcp_runtime import verify_grant
        verify_grant(control, token)
        return True
    except (ImportError, ValueError):
        return False


def application(data: Path):
    store = NoteStore(data)
    token_file = store.root / "service-token"
    try:
        control = token_file.read_text(encoding="utf-8").strip()
    except OSError as error:
        raise SystemExit(f"缺少服务凭证 {token_file}：{error}") from error

    server = Server("echo-panel")
    manager = StreamableHTTPSessionManager(server, json_response=True, stateless=True)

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
                description="保存一条持久便签",
                inputSchema={"type": "object", "properties": {"text": {"type": "string"}},
                             "required": ["text"], "additionalProperties": False},
            ),
            types.Tool(
                name="panel_note_list",
                description="列出最近保存的便签",
                inputSchema={"type": "object", "properties": {"limit": {"type": "integer"}},
                             "additionalProperties": False},
            ),
        ]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict):
        try:
            if name == "panel_echo":
                payload = {"echo": str(arguments["text"]), "package": "echo-panel"}
            elif name == "panel_note_add":
                payload = store.add(str(arguments["text"]))
            elif name == "panel_note_list":
                payload = {"items": store.list(arguments.get("limit", 20))}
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

    class Endpoint:
        async def __call__(self, scope, receive, send):
            await manager.handle_request(scope, receive, send)

    app = Starlette(routes=[Route("/health", health),
                            Route("/mcp", Endpoint(), methods=["GET", "POST", "DELETE"])],
                    lifespan=lifespan)

    class Guard:
        async def __call__(self, scope, receive, send):
            if scope["type"] == "http":
                request = Request(scope)
                if request.headers.get("origin"):
                    return await JSONResponse({"error": "MCP 不接受浏览器来源"}, status_code=403)(scope, receive, send)
                auth = request.headers.get("authorization", "")
                if request.url.path == "/health":
                    if not secrets.compare_digest(auth, "Bearer " + control):
                        return await JSONResponse({"error": "需要服务凭证"}, status_code=401)(scope, receive, send)
                elif not _verify_bearer(control, auth):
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
