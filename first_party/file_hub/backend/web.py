"""Human HTTP API for the File Hub.

The API shares the storage kernel with the MCP surface. Reads follow the local
workspace semantics (anonymous read while no governance accounts exist); writes
require either a real governance account holding ``file.*``/``quota.manage`` or
the local one-use connection used by the knowledge console.
"""
from __future__ import annotations

import os
import re
import secrets
from dataclasses import dataclass

from fastapi import Body, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from .filehub import INLINE_PUT_LIMIT, MAX_FILE_SIZE, FileHub, FileHubError
from .filehub_http import download_headers, etag_matches, parse_range, stream_file
from .service import FileHubService
from first_party._shared.python.auth import admin_secret

FILE_PERMISSIONS = frozenset({'file.read', 'file.write', 'file.delete', 'quota.manage'})


@dataclass(frozen=True)
class Identity:
    actor: str
    actor_kind: str
    permissions: frozenset[str]
    person: object = None  # scope.Person for governance accounts (per-domain checks)


def _bearer(request: Request) -> str | None:
    value = request.headers.get('authorization')
    if value is None or not value.startswith('Bearer '):
        return None
    return value[7:]


def _matches_secret(request: Request, secret: str) -> bool:
    try:
        return secrets.compare_digest(request.headers.get('authorization', ''), 'Bearer ' + secret)
    except TypeError:
        return False


def _integer_header(request: Request, name: str, *, required: bool = True) -> int | None:
    value = request.headers.get(name)
    if value is None:
        if required:
            raise FileHubError(f'{name} header is required', 400, 'invalid_' + name.lower().replace('-', '_'))
        return None
    if not re.fullmatch(r'[0-9]+', value):
        raise FileHubError(f'{name} must be a non-negative integer', 400,
                           'invalid_' + name.lower().replace('-', '_'))
    return int(value)


def _upload_result(value: dict) -> dict:
    return {**value, 'upload_id': value['id']}


def register(app, config):
    store = FileHub(config)
    app.state.filehub = store
    secret = admin_secret(store)
    configured_token = os.environ.get('AGENT_BASE_WEB_TOKEN')
    browser = app.state.browser_auth
    governance = app.state.governance

    @app.exception_handler(FileHubError)
    async def file_error(request, error):
        payload = {'error': str(error), 'code': error.code, 'status': error.status}
        if error.data:
            payload.update(error.data)
        return JSONResponse(payload, status_code=error.status, headers={'Cache-Control': 'no-store'})

    def person(request: Request) -> Identity:
        token = _bearer(request)
        if token is not None:
            try:
                claims = governance.decode(token)
            except (ValueError, TypeError):
                raise FileHubError('Authentication is invalid or expired', 401, 'unauthorized') from None
        else:
            claims = browser.identity(request)
            if claims is None:
                raise FileHubError('Authentication is required', 401, 'unauthorized')
        try:
            principal = governance.principal(claims['sub'])
        except (ValueError, KeyError, TypeError):
            raise FileHubError('Authentication is invalid or expired', 401, 'unauthorized') from None
        if principal.get('status') != 'active':
            raise FileHubError('Authentication is invalid or expired', 401, 'unauthorized')
        if principal.get('user_type') == 'service':
            raise FileHubError('Service accounts cannot use the human file API', 403, 'forbidden')
        user_id = principal['id']
        permissions = set(governance.effective_permissions(user_id, None))
        for membership in governance.store.list_memberships(user_id):
            permissions.update(governance.effective_permissions(user_id, membership['domain_id']))
        from .scope import Person
        return Identity(user_id, 'human', frozenset(permissions), Person(config, user_id))

    def identity(request: Request, permission: str) -> Identity:
        if browser.required():
            current = person(request)
        else:
            local = Identity('local-admin', 'human', FILE_PERMISSIONS)
            if _matches_secret(request, secret):
                current = local
            else:
                cookie = request.cookies.get('files_admin')
                if cookie:
                    try:
                        store.grant(cookie, kind='admin')
                        current = local
                    except FileHubError:
                        current = None
                else:
                    current = None
                if current is None:
                    if configured_token:
                        raise FileHubError('Valid management authentication is required', 401, 'unauthorized')
                    if permission == 'file.read':
                        current = Identity('anonymous', 'human', frozenset({'file.read'}))
                    else:
                        raise FileHubError('Local administrator authentication is required', 401, 'unauthorized')
        if permission not in current.permissions:
            raise FileHubError(f'Missing permission: {permission}', 403, 'forbidden')
        return current

    def guard(current: Identity, permission: str, *, space=None, file_id=None) -> None:
        """The permission must hold in the domain that owns the space or file."""
        from .scope import check_person
        if current.person is None:
            return
        namespace = store.namespace_of(space=space) if space is not None else store.namespace_of(file_id=file_id)
        check_person(config, store, current.person, permission, namespace, current.actor)

    def shown(current: Identity, rows):
        """Spaces a person may see, each with the rights they hold there."""
        from .scope import mode
        if current.person is None:
            return rows
        result = []
        for row in rows:
            rights = current.person.rights(row.get('namespace_id'))
            if rights['can_read'] or mode(config) != 'enforce':
                result.append({**row, **rights})
        return result

    def upload_fields(body: dict) -> dict:
        if not isinstance(body, dict):
            raise FileHubError('Invalid upload fields', 400, 'invalid_upload_fields')
        allowed = {'space', 'path', 'size', 'mime', 'sha256', 'idempotency_key'}
        if set(body) - allowed:
            raise FileHubError('Invalid upload fields', 400, 'invalid_upload_fields')
        return body

    @app.post('/api/files/connect')
    def connect(request: Request, body: dict = Body(...)):
        if browser.required():
            raise FileHubError('Local bootstrap is unavailable when governance accounts exist', 403, 'forbidden')
        if not isinstance(body, dict):
            raise FileHubError('A bootstrap ticket is required', 400, 'invalid_grant')
        store.grant(body.get('ticket', ''), kind='bootstrap', consume=True)
        token = store.issue('admin', {'actor': 'local-admin'}, 43200)
        result = JSONResponse({'connected': True}, headers={'Cache-Control': 'no-store'})
        result.set_cookie('files_admin', token, max_age=43200, httponly=True,
                          secure=request.url.scheme == 'https', samesite='strict', path='/api/files')
        return result

    @app.get('/api/files/status')
    def status(request: Request):
        current = identity(request, 'file.read')
        stats = store.stats()
        service = FileHubService(config).status()
        service.pop('endpoint', None)
        service.pop('data_endpoint', None)
        permissions = sorted(current.permissions)
        return {
            'service': service,
            'permissions': permissions,
            'can_read': 'file.read' in current.permissions,
            'can_write': 'file.write' in current.permissions,
            'can_delete': 'file.delete' in current.permissions,
            'can_manage_quota': 'quota.manage' in current.permissions,
            'spaces': shown(current, stats['spaces']),
            'usage': {key: value for key, value in stats.items() if key != 'spaces'},
            'limits': {'max_file_bytes': MAX_FILE_SIZE, 'inline_put_bytes': INLINE_PUT_LIMIT},
        }

    @app.get('/api/files/spaces')
    def spaces(request: Request):
        return shown(identity(request, 'file.read'), store.spaces())

    @app.post('/api/files/spaces')
    def create_space(request: Request, body: dict = Body(...)):
        current = identity(request, 'quota.manage')
        from agent_base import namespaces as ns
        from .scope import check_person
        body = dict(body) if isinstance(body, dict) else body
        namespace = body.pop('namespace_id', None) if isinstance(body, dict) else None
        if namespace is None:
            namespace = ns.default_domain_id(ns.control_store(config))
        if current.person is not None:
            check_person(config, store, current.person, 'quota.manage', namespace, current.actor)
        return store.save_space(body, actor=current.actor, actor_kind=current.actor_kind,
                                namespace_id=namespace)

    @app.put('/api/files/spaces/{space_id}')
    def update_space(space_id: str, request: Request, body: dict = Body(...)):
        current = identity(request, 'quota.manage')
        guard(current, 'quota.manage', space=space_id)
        return store.save_space(body, space_id, current.actor, current.actor_kind)

    @app.post('/api/files/uploads')
    def create_upload(request: Request, body: dict = Body(...)):
        current = identity(request, 'file.write')
        value = upload_fields(body)
        guard(current, 'file.write', space=value.get('space'))
        created = store.upload_start(
            value.get('space'), value.get('path'), value.get('size'), value.get('mime'),
            value.get('sha256'), value.get('idempotency_key'), current.actor, current.actor_kind,
        )
        return _upload_result(created)

    @app.get('/api/files/uploads/{upload_id}')
    def upload_status(upload_id: str, request: Request):
        current = identity(request, 'file.write')
        return _upload_result(store.upload_status(upload_id, current.actor))

    @app.head('/api/files/uploads/{upload_id}')
    def upload_head(upload_id: str, request: Request):
        current = identity(request, 'file.write')
        progress = store.upload_status(upload_id, current.actor)
        return Response(status_code=200, headers={
            'Upload-Offset': str(progress['received']),
            'Upload-Length': str(progress['size']),
            'Upload-State': progress['state'],
            'Cache-Control': 'no-store',
        })

    @app.put('/api/files/uploads/{upload_id}')
    async def upload_chunk(upload_id: str, request: Request):
        current = identity(request, 'file.write')
        offset = _integer_header(request, 'Upload-Offset')
        progress = store.upload_status(upload_id, current.actor)
        if offset != progress['received']:
            raise FileHubError('Chunk offset does not match received bytes', 409,
                               'upload_offset_mismatch', {'received': progress['received']})
        received = offset
        async for chunk in request.stream():
            if not chunk:
                continue
            progress = store.upload_chunk(upload_id, received, chunk, current.actor)
            received += len(chunk)
        progress['received'] = received
        return _upload_result(progress)

    @app.post('/api/files/uploads/{upload_id}/commit')
    def commit_upload(upload_id: str, request: Request):
        current = identity(request, 'file.write')
        return store.upload_commit(upload_id, current.actor)

    @app.delete('/api/files/uploads/{upload_id}')
    def abort_upload(upload_id: str, request: Request):
        current = identity(request, 'file.write')
        return _upload_result(store.upload_abort(upload_id, current.actor))

    @app.put('/api/files/content')
    async def put_content(request: Request, space: str, path: str, mime: str | None = None):
        current = identity(request, 'file.write')
        guard(current, 'file.write', space=space)
        size = _integer_header(request, 'Content-Length', required=False)
        if size is not None and size > INLINE_PUT_LIMIT:
            raise FileHubError('Single-shot uploads are limited to 32 MiB; use an upload session',
                               413, 'file_too_large', {'inline_put_bytes': INLINE_PUT_LIMIT})
        upload = store.upload_start(space, path, size, mime, uploader=current.actor,
                                    uploader_kind=current.actor_kind)
        writer, declared = store.begin_append(upload['id'], 0)
        received = 0
        try:
            async for chunk in request.stream():
                if not chunk:
                    continue
                received += len(chunk)
                if received > INLINE_PUT_LIMIT:
                    raise FileHubError('Single-shot uploads are limited to 32 MiB; use an upload session',
                                       413, 'file_too_large', {'inline_put_bytes': INLINE_PUT_LIMIT})
                if declared < 0:
                    store.reserve_check(upload['id'], received)
                writer.write(chunk)
            writer.finish()
            return store.upload_commit(upload['id'], current.actor)
        except BaseException:
            writer.abort(True)
            try:
                store.upload_abort(upload['id'], current.actor)
            except FileHubError:
                pass
            raise

    @app.get('/api/files')
    def files(request: Request, space: str, query: str = '', prefix: str = '',
              offset: int = 0, limit: int = 50):
        guard(identity(request, 'file.read'), 'file.read', space=space)
        return store.list_files(space, query, prefix, offset, limit)

    @app.get('/api/files/{file_id}/download')
    def download(file_id: str, request: Request, inline: str | None = None,
                 verify: str | None = None):
        current = identity(request, 'file.read')
        guard(current, 'file.read', file_id=file_id)
        metadata = store.stat(file_id=file_id)
        headers = download_headers(metadata, inline=inline == '1')
        if etag_matches(request.headers.get('if-none-match'), headers['ETag']):
            return Response(status_code=304, headers=headers)
        try:
            selected = parse_range(request.headers.get('range'), metadata['size'])
        except FileHubError as error:
            if error.status != 416:
                raise
            return JSONResponse({'error': str(error), 'code': error.code, 'status': error.status},
                                status_code=416,
                                headers={**headers, 'Content-Range': f"bytes */{metadata['size']}"})
        # The size is always checked before the body starts, so corruption never
        # yields a truncated-but-successful download; a full SHA-256 pass is
        # opt-in because it would re-read a 10 GiB file on every request.
        metadata, fd = store.open_blob(file_id, verify_sha256=verify == 'sha256',
                                       actor=current.actor, actor_kind=current.actor_kind)
        start, end = selected if selected is not None else (0, max(0, metadata['size'] - 1))
        length = end - start + 1 if metadata['size'] else 0
        headers['Content-Length'] = str(length)
        if selected is not None:
            headers['Content-Range'] = f"bytes {start}-{end}/{metadata['size']}"
        return StreamingResponse(stream_file(fd, start, length),
                                 status_code=206 if selected is not None else 200, headers=headers)

    @app.get('/api/files/{file_id}')
    def file(file_id: str, request: Request):
        guard(identity(request, 'file.read'), 'file.read', file_id=file_id)
        return store.stat(file_id=file_id)

    @app.patch('/api/files/{file_id}')
    def move_file(file_id: str, request: Request, body: dict = Body(...)):
        current = identity(request, 'file.write')
        guard(current, 'file.write', file_id=file_id)
        if not isinstance(body, dict) or set(body) != {'path'}:
            raise FileHubError('Exactly one path field is required', 400, 'invalid_path')
        return store.move(file_id, body['path'], current.actor, current.actor_kind)

    @app.delete('/api/files/{file_id}')
    def delete_file(file_id: str, request: Request):
        current = identity(request, 'file.delete')
        guard(current, 'file.delete', file_id=file_id)
        return {'deleted': True, 'file': store.delete(file_id, current.actor, current.actor_kind)}
