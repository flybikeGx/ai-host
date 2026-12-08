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
from .scope import mode as namespace_mode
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
        allowed = {'space', 'domain', 'path', 'size', 'mime', 'sha256', 'idempotency_key'}
        if set(body) - allowed:
            raise FileHubError('Invalid upload fields', 400, 'invalid_upload_fields')
        body = dict(body)
        body['space'] = located(body.pop('domain', None), body.get('space'))
        return body

    def located(domain=None, space=None):
        """Space selector for a request: a domain (id or code), a legacy space, or the default domain."""
        from .scope import default_domain, resolve_domain
        if domain:
            return resolve_domain(config, domain)
        if space:
            return space
        return default_domain(config) or 'default'

    def agents_for(domain_id, default_id):
        """Agents whose File Hub view includes ``domain_id`` (design §3)."""
        from agent_base.repositories import Repositories
        seen, rows = set(), []
        for item in Repositories(config).list():
            if item['repo_id'] in seen:
                continue
            seen.add(item['repo_id'])
            if (item.get('domain_id') or default_id) != domain_id:
                continue
            manifest = item.get('manifest') or {}
            rows.append({'kind': 'repo', 'id': item['repo_id'], 'installation_id': item['id'],
                         'name': manifest.get('name') or item['repo_id'], 'origin': item.get('origin'),
                         'rights': ['read', 'write'], 'enabled': bool(item.get('enabled'))})
        rows.append({'kind': 'default', 'id': 'default', 'name': 'Default Agent', 'rights': ['read', 'write'],
                     'note': '在本域发起的对话；权限不超过发起人本人在本域的权限'})
        rows.append({'kind': 'admin', 'id': 'admin', 'name': 'Admin Agent', 'rights': ['manage'],
                     'note': '平台管理员的管理对话，可访问所有域'})
        return rows

    def domain_rows(current):
        from .scope import default_domain, domains, mode
        spaces = {row['namespace_id']: row for row in store.spaces()}
        default_id = default_domain(config)
        enforced = mode(config) == 'enforce'
        result = []
        for item in domains(config):
            space = spaces.get(item['id'])
            if space is None:
                continue
            if current.person is not None:
                rights = current.person.rights(item['id'])
                if not rights['can_read'] and enforced:
                    continue
            else:
                rights = {'can_read': 'file.read' in current.permissions,
                          'can_write': 'file.write' in current.permissions,
                          'can_delete': 'file.delete' in current.permissions,
                          'can_manage_quota': 'quota.manage' in current.permissions}
            result.append({'id': item['id'], 'code': item['code'], 'name': item['name'], 'state': item['state'],
                           'space_id': space['id'], 'slug': space['slug'], 'enabled': bool(space['enabled']),
                           'quota_bytes': space['quota_bytes'], 'used_bytes': space['used_bytes'],
                           'reserved_bytes': space['reserved_bytes'], 'file_count': space['file_count'],
                           'default': item['id'] == default_id, **rights,
                           'agents': agents_for(item['id'], default_id)})
        if not result and current.person is None:
            # No governance domains yet: the default space is the only file area.
            for space in store.spaces():
                result.append({'id': space.get('namespace_id') or space['slug'], 'code': space['slug'],
                               'name': space['name'], 'state': 'active', 'space_id': space['id'],
                               'slug': space['slug'], 'enabled': bool(space['enabled']),
                               'quota_bytes': space['quota_bytes'], 'used_bytes': space['used_bytes'],
                               'reserved_bytes': space['reserved_bytes'], 'file_count': space['file_count'],
                               'default': space['slug'] == 'default', **{
                                   'can_read': 'file.read' in current.permissions,
                                   'can_write': 'file.write' in current.permissions,
                                   'can_delete': 'file.delete' in current.permissions,
                                   'can_manage_quota': 'quota.manage' in current.permissions},
                               'agents': agents_for(space.get('namespace_id'), space.get('namespace_id'))})
        return result

    def can_assign(current):
        if current.person is not None:
            return bool(current.person.platform_admin)
        return current.actor == 'local-admin'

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
            'domains': domain_rows(current),
            'namespace_mode': namespace_mode(config),
            'can_assign_agents': can_assign(current),
            'usage': {key: value for key, value in stats.items() if key != 'spaces'},
            'limits': {'max_file_bytes': MAX_FILE_SIZE, 'inline_put_bytes': INLINE_PUT_LIMIT},
        }

    @app.get('/api/files/spaces')
    def spaces(request: Request):
        return shown(identity(request, 'file.read'), store.spaces())

    @app.get('/api/files/domains')
    def list_domains(request: Request):
        return domain_rows(identity(request, 'file.read'))

    @app.put('/api/files/spaces/{space_id}')
    def update_space(space_id: str, request: Request, body: dict = Body(...)):
        current = identity(request, 'quota.manage')
        guard(current, 'quota.manage', space=space_id)
        return store.save_space(body, space_id, current.actor, current.actor_kind)

    @app.post('/api/files/folders')
    def make_folder(request: Request, body: dict = Body(...)):
        current = identity(request, 'file.write')
        if not isinstance(body, dict) or set(body) - {'domain', 'space', 'path'}:
            raise FileHubError('Invalid folder fields', 400, 'invalid_path')
        space = located(body.get('domain'), body.get('space'))
        guard(current, 'file.write', space=space)
        return store.make_folder(space, body.get('path'), current.actor, current.actor_kind)

    @app.post('/api/files/folders/move')
    def move_folder(request: Request, body: dict = Body(...)):
        current = identity(request, 'file.write')
        if not isinstance(body, dict) or set(body) - {'domain', 'space', 'from', 'to'}:
            raise FileHubError('Invalid folder fields', 400, 'invalid_path')
        space = located(body.get('domain'), body.get('space'))
        guard(current, 'file.write', space=space)
        return store.move_folder(space, body.get('from'), body.get('to'), current.actor, current.actor_kind)

    @app.delete('/api/files/folders')
    def delete_folder(request: Request, path: str, domain: str | None = None, space: str | None = None):
        current = identity(request, 'file.delete')
        selected = located(domain, space)
        guard(current, 'file.delete', space=selected)
        return {'deleted': True, **store.delete_folder(selected, path, current.actor, current.actor_kind)}

    @app.post('/api/files/copy')
    def copy_files(request: Request, body: dict = Body(...)):
        """Copy a file or folder, possibly across domains: read at the source,
        write at the target. No bytes are copied (shared, copy-on-write blobs)."""
        current = identity(request, 'file.write')
        allowed = {'file_id', 'from_domain', 'folder', 'to_domain', 'to_path', 'overwrite'}
        if not isinstance(body, dict) or set(body) - allowed:
            raise FileHubError('Invalid copy fields', 400, 'invalid_arguments')
        target = located(body.get('to_domain'))
        guard(current, 'file.write', space=target)
        overwrite = bool(body.get('overwrite', False))
        if body.get('file_id'):
            guard(current, 'file.read', file_id=body['file_id'])
            return store.copy(target, body.get('to_path') or '', file_id=body['file_id'], overwrite=overwrite,
                              actor=current.actor, actor_kind=current.actor_kind)
        if 'folder' not in body:
            raise FileHubError('Provide file_id or folder', 400, 'invalid_file_selector')
        source = located(body.get('from_domain'))
        guard(current, 'file.read', space=source)
        return store.copy(target, body.get('to_path') or '', source_space=source, source_folder=body['folder'],
                          overwrite=overwrite, actor=current.actor, actor_kind=current.actor_kind)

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
    async def put_content(request: Request, path: str, space: str | None = None, domain: str | None = None,
                          mime: str | None = None):
        current = identity(request, 'file.write')
        space = located(domain, space)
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
    def files(request: Request, space: str | None = None, domain: str | None = None, folder: str | None = None,
              query: str = '', prefix: str = '', offset: int = 0, limit: int = 50):
        space = located(domain, space)
        guard(identity(request, 'file.read'), 'file.read', space=space)
        if folder is None and prefix:
            # Legacy flat listing filtered by a path prefix.
            return store.list_files(space, query, prefix, offset, limit)
        return store.list_folder(space, folder or '', offset, limit, query)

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
