"""Bounded MCP tools for the shared File Hub.

MCP is the control plane: inline content stays within 1 MiB per request and
responses are trimmed to 8000 characters. Bulk transfer always goes through the
short-lived HTTP data-plane URLs returned by ``file_upload_start`` and
``file_download_url``.
"""
from __future__ import annotations

import base64
import binascii
import json
import time

from .filehub import MAX_FILE_SIZE, FileHubError

STRING = {'type': 'string'}
OFFSET = {'type': 'integer', 'minimum': 0}
CONTENT = {'type': 'string', 'maxLength': 1400000}
MAX_INLINE_CHARS = 8000
# Recommended data-plane block; the client may choose its own ≤ chunk size.
UPLOAD_CHUNK_SIZE = 8 * 1024 * 1024
UPLOAD_GRANT_SECONDS = 3600
DOWNLOAD_GRANT_SECONDS = 900


def definition(name, description, properties, required=()):
    return {'name': name, 'description': description, 'inputSchema': {
        'type': 'object', 'properties': properties, 'required': list(required),
        'additionalProperties': False}}


TOOLS = [
    definition('file_spaces', '列出你可见的空间（按所属域划分）、用量和配额；只读。', {}),
    definition('file_list', '分页列出文件元数据，不返回正文。', {
        'space': STRING, 'query': STRING, 'prefix': STRING, 'offset': OFFSET,
        'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100, 'default': 50}}, ('space',)),
    definition('file_stat', '按 file_id 或 space+path 查看文件元数据和 revision。', {
        'file_id': STRING, 'space': STRING, 'path': STRING}),
    definition('file_put', '上传不超过 1 MiB 的 base64 正文；覆盖时 revision 增加。', {
        'space': STRING, 'path': STRING, 'content_base64': CONTENT, 'mime': STRING,
        'if_match_sha256': STRING, 'idempotency_key': STRING},
        ('space', 'path', 'content_base64')),
    definition('file_get', '读取 base64 文件片段；使用 next_offset 循环到 null。', {
        'file_id': STRING, 'offset': OFFSET,
        'max_bytes': {'type': 'integer', 'minimum': 1, 'maximum': 4096, 'default': 4096}}, ('file_id',)),
    definition('file_move', '在同一空间内移动或重命名文件。', {
        'file_id': STRING, 'path': STRING}, ('file_id', 'path')),
    definition('file_delete', '删除文件并回收无引用内容。', {'file_id': STRING}, ('file_id',)),
    definition('file_upload_start', '创建分片上传，返回可用 curl 直接续传的 HTTP upload_url 与短期凭证；'
                                    '先做大小/配额/磁盘预检。', {
        'space': STRING, 'path': STRING, 'size': OFFSET, 'mime': STRING, 'sha256': STRING,
        'idempotency_key': STRING}, ('space', 'path', 'size')),
    definition('file_upload_chunk', '按 received 偏移追加 base64 分片（≤1 MiB）；偏移不符返回 409 和 received。'
                                    '10 GiB 文件改用 upload_url 的 HTTP 数据面。', {
        'upload_id': STRING, 'offset': OFFSET, 'content_base64': CONTENT},
        ('upload_id', 'offset', 'content_base64')),
    definition('file_upload_status', '查询分片上传状态与 received。', {'upload_id': STRING}, ('upload_id',)),
    definition('file_upload_commit', '校验 size/sha256 并原子完成上传。', {'upload_id': STRING}, ('upload_id',)),
    definition('file_upload_abort', '中止分片上传并删除暂存内容。', {'upload_id': STRING}, ('upload_id',)),
    definition('file_download_url', '返回带短期凭证、支持 Range 的 HTTP 下载 URL；大文件必须走它。', {
        'file_id': STRING, 'expires': {'type': 'integer', 'minimum': 1, 'maximum': 86400}}, ('file_id',)),
]


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def decode_content(value):
    try:
        result = base64.b64decode(value, validate=True)
    except (ValueError, TypeError, binascii.Error):
        raise FileHubError('Invalid base64 content', 400, 'invalid_base64') from None
    if len(result) > 1024 * 1024:
        raise FileHubError('MCP content exceeds the 1 MiB limit', 413, 'chunk_too_large')
    return result


def bounded(result, key=None, offset=0):
    """Trim list results until the serialized response fits the 8000-character cap."""
    if key:
        while len(encoded(result)) > MAX_INLINE_CHARS - 200 and len(result[key]) > 1:
            result[key].pop()
            result['next_offset'] = offset + len(result[key])
    if len(encoded(result)) > MAX_INLINE_CHARS:
        raise FileHubError('Response exceeds the 8000 character budget; narrow the request', 400,
                           'response_too_large')
    return result


def upload_view(store, created, base_url, actor, kind):
    """Compose the resumable data-plane view for an upload session.

    The URL and the credential are re-issued on every call, so an idempotent
    replay or a service restart (a new loopback port) never hands the caller a
    stale endpoint.
    """
    credential = data_token(store, 'upload', {
        'upload_id': created['id'], 'space_id': created['space_id'], 'actor': actor,
        'actor_kind': kind}, UPLOAD_GRANT_SECONDS)
    return {**created, 'upload_id': created['id'],
            'upload_url': (base_url.rstrip('/') if base_url else '') + '/data/uploads/' + created['id'],
            'authorization': credential['authorization'],
            'credential_expires_at': credential['expires_at'],
            'session_expires_at': store.upload_expires_at(created['id']),
            'chunk_size': UPLOAD_CHUNK_SIZE, 'max_file_bytes': MAX_FILE_SIZE,
            'offset_source': 'HEAD the upload_url and send its Upload-Offset header on PUT'}


def data_token(store, kind, definition, seconds):
    """Issue a data-plane credential that can only reach one object."""
    expires_at = time.time() + seconds
    definition = {**definition, 'expires_at': expires_at}
    return {'authorization': 'Bearer ' + store.issue(kind, definition, seconds),
            'expires_at': expires_at}


def call(store, grant, name, arguments, base_url=None):
    import jsonschema
    selected = next((tool for tool in TOOLS if tool['name'] == name), None)
    if not selected:
        raise FileHubError('Tool does not exist', 404, 'tool_not_found')
    try:
        jsonschema.validate(arguments, selected['inputSchema'])
    except jsonschema.ValidationError as error:
        raise FileHubError('Invalid tool arguments: ' + error.message[:240], 400, 'invalid_arguments') from None
    args = dict(arguments)
    actor = grant.get('actor') or grant.get('agent_id') or 'agent'
    kind = grant.get('actor_kind') or 'agent'
    from . import scope
    scope.check_tool(store.config, store, grant, name, args)
    if name == 'file_spaces':
        keys = ('id', 'slug', 'name', 'enabled', 'quota_bytes', 'used_bytes', 'reserved_bytes', 'file_count',
                'namespace_id')
        rows = scope.visible_spaces(store.config, grant.get('view'), store.spaces())
        return bounded({'spaces': [{key: row.get(key) for key in keys} for row in rows
                                   if row['enabled']]}, 'spaces')
    if name == 'file_list':
        offset = args.get('offset', 0)
        result = store.list_files(args['space'], args.get('query', ''), args.get('prefix', ''),
                                  offset, args.get('limit', 50))
        return bounded(result, 'items', offset)
    if name == 'file_stat':
        if not args.get('file_id') and not (args.get('space') and args.get('path')):
            raise FileHubError('Provide file_id or space+path', 400, 'invalid_file_selector')
        return store.stat(file_id=args.get('file_id'), space=args.get('space'), path=args.get('path'))
    if name == 'file_put':
        return store.put(args['space'], args['path'], decode_content(args['content_base64']),
                         args.get('mime'), args.get('if_match_sha256'), args.get('idempotency_key'),
                         actor, kind)
    if name == 'file_get':
        result = store.read(args['file_id'], args.get('offset', 0), args.get('max_bytes', 4096),
                            actor=actor, actor_kind=kind)
        result['content_base64'] = base64.b64encode(result.pop('content')).decode('ascii')
        return bounded(result)
    if name == 'file_move':
        return store.move(args['file_id'], args['path'], actor, kind)
    if name == 'file_delete':
        return {'deleted': True, 'file': store.delete(args['file_id'], actor, kind)}
    if name == 'file_upload_start':
        created = store.upload_start(args['space'], args['path'], args['size'], args.get('mime'),
                                     args.get('sha256'), args.get('idempotency_key'), actor, kind)
        return upload_view(store, created, base_url, actor, kind)
    if name == 'file_upload_chunk':
        return store.upload_chunk(args['upload_id'], args['offset'],
                                  decode_content(args['content_base64']), actor)
    if name == 'file_upload_status':
        # Status also refreshes the data-plane URL/credential so a client can
        # resume after this process restarted on a different loopback port.
        return upload_view(store, store.upload_status(args['upload_id'], actor),
                           base_url, actor, kind)
    if name == 'file_upload_commit':
        return store.upload_commit(args['upload_id'], actor)
    if name == 'file_upload_abort':
        return store.upload_abort(args['upload_id'], actor)
    metadata = store.stat(file_id=args['file_id'])
    seconds = args.get('expires', DOWNLOAD_GRANT_SECONDS)
    credential = data_token(store, 'file', {
        'file_id': metadata['id'], 'sha256': metadata['sha256'], 'actor': actor,
        'actor_kind': kind}, seconds)
    return {'file_id': metadata['id'], 'path': metadata['path'], 'size': metadata['size'],
            'sha256': metadata['sha256'], 'revision': metadata['revision'],
            'download_url': (base_url.rstrip('/') if base_url else '') + '/data/files/' + metadata['id'],
            'authorization': credential['authorization'],
            'expires_at': credential['expires_at'],
            'headers': {'Authorization': credential['authorization']}}
