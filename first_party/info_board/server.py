"""Shared Streamable HTTP MCP entry for the Info Board package.

Run as ``python first_party/info_board/server.py --port P --data D`` or via the
package manifest (``service.runtime.argv``). The process binds loopback only,
serves ``/health`` for the platform probe and ``/mcp`` for Streamable HTTP MCP.
The control token lives in ``<data>/service-token``. Agent grants are the
platform's Ed25519-signed v2 view grants, verified with the public key from
``AGENT_BASE_NAMESPACE_PUBLIC_KEY`` through the namespace SDK; the legacy HMAC
v1 grant (author only, no view) is still accepted in shadow mode.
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

# Allow both ``python first_party/info_board/server.py`` and
# ``python -m first_party.info_board.server`` without requiring an install step.
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from agent_base.mcp_runtime import verify_grant  # noqa: E402
from first_party._shared.python import namespaces as sdk  # noqa: E402
from first_party.info_board.backend.mcp import TOOLS, call  # noqa: E402
from first_party.info_board.backend.store import InfoBoard, InfoBoardError  # noqa: E402


TOOLS_WRITE = {'info_create': True, 'info_update': True, 'info_delete': True}


def error_payload(error):
    status = getattr(error, 'status', 400)
    code = getattr(error, 'code', 'invalid')
    return {'error': str(error)[:300], 'code': code, 'status': status}, status


def application(data: Path):
    store = InfoBoard(data)
    server = Server('info-board')
    manager = StreamableHTTPSessionManager(server, json_response=True, stateless=True)
    token_file = store.root / 'service-token'
    try:
        control = token_file.read_text(encoding='utf-8').strip()
    except OSError as error:
        raise SystemExit(f'缺少服务凭证 {token_file}：{error}') from error

    def shadow_deny(event):
        with store.connection(True) as c:
            store.audit(c, 'namespace.shadow_deny', event.get('namespace') or '-',
                        {k: v for k, v in event.items() if k != 'actor'}, event.get('actor', 'agent'))

    enforcer = sdk.Enforcer(on_shadow_deny=shadow_deny)
    key_file = os.environ.get('AGENT_BASE_NAMESPACE_PUBLIC_KEY')
    platform = sdk.PlatformClient('info-board', control)

    def grant(request):
        token = request.headers.get('authorization', '').removeprefix('Bearer ')
        if secrets.compare_digest(token, control):
            return {'actor': 'local-admin', 'kind': 'agent'}
        if token.count('.') == 2 and not token.startswith('v1.') and key_file:
            try:
                claims = sdk.verify_grant(token, Path(key_file).read_bytes(), audience='info-board')
            except (sdk.NamespaceDenied, OSError):
                raise InfoBoardError('信息台授权无效或已过期', 401, 'unauthorized') from None
            subject = claims.get('sub', {})
            return {'actor': subject.get('id') or 'agent', 'kind': subject.get('kind') or 'agent',
                    'view': claims['view'], 'token': token}
        if enforcer.enforcing:
            raise InfoBoardError('需要带命名空间视图的授权', 401, 'unauthorized')
        try:
            return verify_grant(control, token)
        except ValueError:
            raise InfoBoardError('信息台授权无效或已过期', 401, 'unauthorized') from None

    def registry():
        try:
            return platform.registry()
        except Exception:  # noqa: BLE001 - codes are a convenience; ids always work
            return None

    @server.list_tools()
    async def tools():
        return [types.Tool(**tool) for tool in TOOLS]

    @server.call_tool()
    async def invoke(name, arguments):
        request = server.request_context.request
        try:
            current = grant(request)
            if current.get('token') and enforcer.enforcing and TOOLS_WRITE.get(name):
                # Writes re-check the grant live (membership or turn may have ended).
                live = platform.introspect(current['token'])
                if not live.get('active'):
                    raise InfoBoardError('授权已失效：' + str(live.get('reason', '')), 401, 'unauthorized')
                if 'view' in live:
                    current['view'] = live['view']
            result = call(store, current, name, arguments, enforcer=enforcer, registry=registry())
            text = json.dumps(result, ensure_ascii=False, separators=(',', ':'))
        except Exception as error:
            payload, _ = error_payload(error)
            return types.CallToolResult(isError=True, content=[
                types.TextContent(type='text', text=json.dumps(payload, ensure_ascii=False,
                                                               separators=(',', ':')))])
        return [types.TextContent(type='text', text=text)]

    @asynccontextmanager
    async def lifespan(app):
        async with manager.run():
            yield

    async def health(request):
        return JSONResponse({'pid': os.getpid(), 'stats': store.stats()})

    async def namespaces_sync(request):
        """Desired-state push from the platform (control credential only)."""
        if not secrets.compare_digest(request.headers.get('authorization', ''), 'Bearer ' + control):
            return JSONResponse({'error': '需要服务凭证', 'code': 'unauthorized'}, status_code=401)
        try:
            return JSONResponse(platform.accept(await request.json()))
        except (sdk.NamespaceDenied, ValueError) as error:
            return JSONResponse({'error': str(error), 'code': 'invalid_registry'}, status_code=400)

    class Endpoint:
        async def __call__(self, scope, receive, send):
            await manager.handle_request(scope, receive, send)

    app = Starlette(routes=[Route('/health', health),
                            Route('/namespaces/sync', namespaces_sync, methods=['POST']),
                            Route('/mcp', Endpoint(), methods=['GET', 'POST', 'DELETE'])],
                    lifespan=lifespan)

    class Guard:
        async def __call__(self, scope, receive, send):
            if scope['type'] == 'http':
                request = Request(scope)
                if request.headers.get('origin'):
                    payload = {'error': 'MCP 不接受浏览器来源', 'code': 'forbidden', 'status': 403}
                    return await JSONResponse(payload, status_code=403)(scope, receive, send)
                try:
                    if request.url.path in ('/health', '/namespaces/sync'):
                        if not secrets.compare_digest(request.headers.get('authorization', ''),
                                                      'Bearer ' + control):
                            raise InfoBoardError('需要服务凭证', 401, 'unauthorized')
                    else:
                        grant(request)
                except InfoBoardError as error:
                    payload, status = error_payload(error)
                    return await JSONResponse(payload, status_code=status)(scope, receive, send)
            await app(scope, receive, send)

    return Guard()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, required=True)
    parser.add_argument('--data', required=True)
    args = parser.parse_args()
    uvicorn.run(application(Path(args.data)), host='127.0.0.1', port=args.port,
                log_level='warning', timeout_graceful_shutdown=5)


if __name__ == '__main__':
    main()
