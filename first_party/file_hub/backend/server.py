"""Authenticated Streamable HTTP MCP process and HTTP data plane for the File Hub.

The MCP surface is the control plane. The same process also serves the bulk data
plane on ``/data/...``: upload sessions accept streamed, resumable byte ranges
and files stream out with Range support, both authenticated by short-lived
object-scoped credentials instead of the MCP grant.
"""
import argparse
import json
import os
import secrets
import socket
from contextlib import asynccontextmanager

import uvicorn
from mcp import types
from mcp.server import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from agent_base.config import Config
from .filehub import MAX_FILE_SIZE, FileHub, FileHubError
from .filehub_http import download_headers, etag_matches, parse_range, stream_file
from .mcp import TOOLS, call
from . import scope
from agent_base.processes import identity


def error_payload(error, fallback=False):
    if isinstance(error, FileHubError):
        payload = {'error': str(error)[:300], 'code': error.code, 'status': error.status}
        if error.data:
            payload.update(error.data)
        return payload, error.status
    return {'error': 'File Hub operation failed', 'code': 'internal_error', 'status': 500}, 500


def bearer(request):
    authorization = request.headers.get('authorization', '')
    if not authorization.startswith('Bearer '):
        raise FileHubError('Bearer credential is required', 401, 'grant_invalid')
    return authorization[7:]


def upload_credential(store, request, upload_id):
    value = store.grant(bearer(request), kind='upload')
    if value.get('upload_id') != upload_id:
        # Another upload's credential must not reach this staging file.
        raise FileHubError('Credential does not cover this upload', 403, 'grant_forbidden')
    return value


def file_credential(store, request, file_id):
    value = store.grant(bearer(request), kind='file')
    if value.get('file_id') != file_id:
        raise FileHubError('Credential does not cover this file', 403, 'grant_forbidden')
    return value


async def translate(request, error):
    """Route-level translation so a failed stream never becomes an HTML 500."""
    payload, status = error_payload(error)
    return JSONResponse(payload, status_code=status, headers={'Cache-Control': 'no-store'})


def data_routes(store, base_url=''):
    """The upload/download data plane; every route is object- or view-scoped."""

    async def upload_progress(request):
        upload_id = request.path_params['upload_id']
        upload_credential(store, request, upload_id)
        row = store.upload_status(upload_id)
        return Response(status_code=200, headers={
            'Upload-Offset': str(row['received']),
            'Upload-Length': str(row['size']),
            'Upload-State': row['state'],
            'Cache-Control': 'no-store',
        })

    async def upload_append(request):
        upload_id = request.path_params['upload_id']
        upload_credential(store, request, upload_id)
        offset = request.headers.get('upload-offset')
        if offset is None:
            raise FileHubError('Upload-Offset header is required', 400, 'invalid_upload_offset')
        if not offset.isdigit():
            raise FileHubError('Upload-Offset must be a non-negative integer', 400, 'invalid_upload_offset')
        writer, declared = store.begin_append(upload_id, int(offset))
        try:
            async for chunk in request.stream():
                if not chunk:
                    continue
                if writer.received + len(chunk) > MAX_FILE_SIZE or (
                        declared >= 0 and writer.received + len(chunk) > declared):
                    raise FileHubError('Chunk exceeds the declared or maximum file size', 413,
                                       'file_too_large')
                writer.write(chunk)
            row = writer.finish()
        except BaseException:
            writer.abort(True)
            raise
        return JSONResponse({'upload_id': row['id'], 'received': row['received'],
                             'size': row['size'], 'state': row['state']},
                            headers={'Upload-Offset': str(row['received']), 'Cache-Control': 'no-store'})

    async def upload_commit(request):
        upload_id = request.path_params['upload_id']
        upload_credential(store, request, upload_id)
        return JSONResponse(store.upload_commit(upload_id))

    async def upload_abort(request):
        upload_id = request.path_params['upload_id']
        upload_credential(store, request, upload_id)
        return JSONResponse(store.upload_abort(upload_id))

    def serve(request, file_id, actor='data-plane', kind='agent'):
        metadata = store.stat(file_id=file_id)
        headers = download_headers(metadata)
        if request.method == 'HEAD':
            headers['Content-Length'] = str(metadata['size'])
            return Response(status_code=200, headers=headers)
        etag = headers['ETag']
        if etag_matches(request.headers.get('if-none-match'), etag):
            return Response(status_code=304, headers=headers)
        try:
            selected = parse_range(request.headers.get('range'), metadata['size'])
        except FileHubError as error:
            return JSONResponse({'error': str(error), 'code': error.code, 'status': error.status},
                                status_code=416,
                                headers={**headers, 'Content-Range': f"bytes */{metadata['size']}"})
        metadata, fd = store.open_blob(file_id, actor=actor, actor_kind=kind)
        start, end = selected if selected is not None else (0, max(0, metadata['size'] - 1))
        length = end - start + 1 if metadata['size'] else 0
        headers['Content-Length'] = str(length)
        if selected is not None:
            headers['Content-Range'] = f"bytes {start}-{end}/{metadata['size']}"
        return StreamingResponse(stream_file(fd, start, length),
                                 status_code=206 if selected is not None else 200, headers=headers)

    async def file_download(request):
        file_id = request.path_params['file_id']
        value = file_credential(store, request, file_id)
        return serve(request, file_id, value.get('actor', 'data-plane'), value.get('actor_kind', 'agent'))

    # -- Agent direct transfer: the run's own grant, streamed bytes, no base64.
    # These back the `fh` shell client; the namespace view is checked exactly
    # as for the MCP tools.
    def agent(request):
        grant = store.grant(bearer(request))
        return grant, grant.get('actor') or 'agent', grant.get('actor_kind') or 'agent'

    async def agent_put(request):
        grant, actor, kind = agent(request)
        query = dict(request.query_params)
        if not query.get('path'):
            raise FileHubError('path is required', 400, 'invalid_path')
        selector = scope.locate(store.config, grant, query, write=True)
        scope.authorize(store.config, store, grant, store.namespace_of(space=selector), 'write', 'file_put')
        length = request.headers.get('content-length')
        size = int(length) if length and length.isdigit() else None
        upload = store.upload_start(selector, query['path'], size, query.get('mime'),
                                    request.headers.get('x-content-sha256'), None, actor, kind)
        writer, declared = store.begin_append(upload['id'], 0)
        writer.track_digest()
        checked = 0
        try:
            async for chunk in request.stream():
                if not chunk:
                    continue
                if writer.received + len(chunk) > MAX_FILE_SIZE or (
                        declared >= 0 and writer.received + len(chunk) > declared):
                    raise FileHubError('Body exceeds the declared or maximum file size', 413, 'file_too_large')
                writer.write(chunk)
                if declared < 0 and writer.received - checked >= 64 * 1024 * 1024:
                    store.reserve_check(upload['id'], writer.received)
                    checked = writer.received
            if declared < 0:
                store.reserve_check(upload['id'], writer.received)
            streamed = writer.digest()
            writer.finish()
            return JSONResponse(store.upload_commit(upload['id'], actor, streamed_sha256=streamed))
        except BaseException:
            writer.abort(True)
            try:
                store.upload_abort(upload['id'], actor)
            except FileHubError:
                pass
            raise

    async def agent_get(request):
        grant, actor, kind = agent(request)
        query = dict(request.query_params)
        if query.get('file_id'):
            file_id = query['file_id']
            scope.authorize(store.config, store, grant, store.namespace_of(file_id=file_id), 'read', 'file_get')
        else:
            if not query.get('path'):
                raise FileHubError('Provide file_id or path', 400, 'invalid_file_selector')
            selector = scope.locate(store.config, grant, query)
            scope.authorize(store.config, store, grant, store.namespace_of(space=selector), 'read', 'file_get')
            file_id = store.stat(space=selector, path=query['path'])['id']
        return serve(request, file_id, actor, kind)

    async def agent_call(request):
        grant, _, _ = agent(request)
        try:
            body = await request.json()
        except ValueError:
            raise FileHubError('A JSON body is required', 400, 'invalid_arguments') from None
        if not isinstance(body, dict) or not isinstance(body.get('tool'), str) \
                or not isinstance(body.get('arguments', {}), dict):
            raise FileHubError('Body must be {"tool": ..., "arguments": {...}}', 400, 'invalid_arguments')
        return JSONResponse(call(store, grant, body['tool'], body.get('arguments', {}), base_url))

    return [
        Route('/data/uploads/{upload_id}', upload_progress, methods=['HEAD']),
        Route('/data/uploads/{upload_id}', upload_append, methods=['PUT']),
        Route('/data/uploads/{upload_id}', upload_abort, methods=['DELETE']),
        Route('/data/uploads/{upload_id}/commit', upload_commit, methods=['POST']),
        Route('/data/files/{file_id}', file_download, methods=['GET', 'HEAD']),
        Route('/data/agent/files', agent_put, methods=['PUT']),
        Route('/data/agent/files', agent_get, methods=['GET', 'HEAD']),
        Route('/data/agent/call', agent_call, methods=['POST']),
    ]


def application(config, root=None, public_url=None):
    store = FileHub(config, root)
    server = Server('file-hub')
    manager = StreamableHTTPSessionManager(server, json_response=True, stateless=True)
    control = (store.root / 'service-token').read_text().strip()
    base_url = (public_url or config.file_hub.get('public_url') or '').strip().rstrip('/')

    def grant(request):
        return store.grant(bearer(request))

    @server.list_tools()
    async def tools():
        return [types.Tool(**tool) for tool in TOOLS]

    @server.call_tool()
    async def invoke(name, arguments):
        try:
            result = call(store, grant(server.request_context.request), name, arguments, base_url)
            text = json.dumps(result, ensure_ascii=False, separators=(',', ':'))
        except Exception as error:
            payload, _ = error_payload(error)
            return types.CallToolResult(isError=True, content=[types.TextContent(
                type='text', text=json.dumps(payload, ensure_ascii=False, separators=(',', ':')))])
        return [types.TextContent(type='text', text=text)]

    @asynccontextmanager
    async def lifespan(app):
        async with manager.run():
            yield

    async def health(request):
        return JSONResponse({'pid': os.getpid(), 'stats': store.stats()})

    class Endpoint:
        async def __call__(self, scope, receive, send):
            await manager.handle_request(scope, receive, send)

    routes = [Route('/health', health),
              Route('/mcp', Endpoint(), methods=['GET', 'POST', 'DELETE']), *data_routes(store, base_url)]
    app = Starlette(routes=routes, lifespan=lifespan)
    app.add_exception_handler(FileHubError, translate)

    class Guard:
        async def __call__(self, scope, receive, send):
            if scope['type'] == 'http':
                request = Request(scope)
                if request.headers.get('origin'):
                    response = JSONResponse({'error': 'Browser origins are rejected', 'code': 'forbidden',
                                             'status': 403}, status_code=403)
                    return await response(scope, receive, send)
                try:
                    if request.url.path == '/health':
                        if not secrets.compare_digest(request.headers.get('authorization', ''), 'Bearer ' + control):
                            raise FileHubError('Service credential is required', 401, 'grant_invalid')
                    elif request.url.path.startswith('/data/'):
                        # Each data route re-checks the object scope itself.
                        bearer(request)
                    else:
                        grant(request)
                except FileHubError as error:
                    payload, status = error_payload(error)
                    return await JSONResponse(payload, status_code=status)(scope, receive, send)
            await app(scope, receive, send)

    return Guard()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', required=True)
    parser.add_argument('--data')
    args = parser.parse_args()
    config = Config.load(args.config)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        public_url = (config.file_hub.get('public_url') or f'http://127.0.0.1:{port}').rstrip('/')
        item = {'pid': os.getpid(), 'birth': identity(os.getpid()),
                'endpoint': f'http://127.0.0.1:{port}/mcp', 'data_endpoint': public_url}
        store = FileHub(config, args.data)
        temporary = store.root / 'service.json.tmp'
        temporary.write_text(json.dumps(item), encoding='utf-8')
        os.chmod(temporary, 0o600)
        temporary.replace(store.root / 'service.json')
        uvicorn.Server(uvicorn.Config(application(config, args.data, public_url),
                                      log_level='warning', timeout_graceful_shutdown=5)).run(sockets=[sock])


if __name__ == '__main__':
    main()
