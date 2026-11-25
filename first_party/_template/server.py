"""Minimal Streamable HTTP MCP used by the first-party package template.

Scaffold with ``agent-base mcp new <id>`` (or copy ``first_party/_template`` to
``first_party/<id>/`` with ``-`` replaced by ``_``), then replace this module's
tools and ``mcp.yaml``. The service keeps the control-plane contract: bind
loopback only, serve ``/health`` for the platform probe and ``/mcp`` for
Streamable HTTP MCP, and reject browser ``Origin`` headers.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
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

REPO_ROOT = Path(__file__).resolve().parents[2]
if (REPO_ROOT / "src").is_dir() and str(REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "src"))


def _verify_bearer(control: str | None, header: str) -> bool:
    if not control:
        return True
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
    data.mkdir(parents=True, exist_ok=True, mode=0o700)
    token_file = data / "service-token"
    control = token_file.read_text(encoding="utf-8").strip() if token_file.is_file() else None
    server = Server("example-package")
    manager = StreamableHTTPSessionManager(server, json_response=True, stateless=True)

    @server.list_tools()
    async def list_tools():
        return [types.Tool(name="echo", description="回显输入文本",
                           inputSchema={"type": "object", "properties": {"text": {"type": "string"}},
                                        "required": ["text"], "additionalProperties": False})]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict):
        if name != "echo":
            raise ValueError(f"未知工具：{name}")
        return [types.TextContent(type="text", text=json.dumps({"echo": arguments["text"]}, ensure_ascii=False))]

    @asynccontextmanager
    async def lifespan(app):
        async with manager.run():
            yield

    async def health(request):
        return JSONResponse({"ok": True, "pid": os.getpid(), "package": "example-package"})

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
                if control:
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
