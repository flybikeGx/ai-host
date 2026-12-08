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


DOMAIN = {'type': 'string', 'description': '域 code 或 id；省略时为你所在的域（Admin 写入必须指明）'}
FOLDER = {'type': 'string', 'description': '文件夹路径，如 reports/2026；空字符串为根'}
LEGACY_SPACE = {'type': 'string', 'description': '已废弃：旧空间标识，等同于域 code'}

TOOLS = [
    definition('file_domains', '列出你可用的域（每个域一个文件区）、你在其中的权限、用量和配额；只读。', {}),
    definition('file_list', '列出某域某文件夹下的子文件夹和文件元数据（不返回正文）；带 query 时在该文件夹下递归搜索。', {
        'domain': DOMAIN, 'folder': FOLDER, 'query': STRING, 'offset': OFFSET,
        'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100, 'default': 50},
        'space': LEGACY_SPACE, 'prefix': {'type': 'string', 'description': '已废弃：同 folder'}}),
    definition('file_stat', '按 file_id 或 domain+path 查看文件元数据和 revision。', {
        'file_id': STRING, 'domain': DOMAIN, 'path': STRING, 'space': LEGACY_SPACE}),
    definition('file_put', '写入不超过 1 MiB 的小文件（base64）；覆盖时 revision 增加。'
                           '较大或较多的文件请在 shell 中用 $AGENT_BASE_FILE_HUB_CLI put 直传。', {
        'domain': DOMAIN, 'path': STRING, 'content_base64': CONTENT, 'mime': STRING,
        'if_match_sha256': STRING, 'idempotency_key': STRING, 'space': LEGACY_SPACE},
        ('path', 'content_base64')),
    definition('file_get', '读取 base64 文件片段（≤4096 字节，适合看一小段）；'
                           '取整个文件请在 shell 中用 $AGENT_BASE_FILE_HUB_CLI get。', {
        'file_id': STRING, 'offset': OFFSET,
        'max_bytes': {'type': 'integer', 'minimum': 1, 'maximum': 4096, 'default': 4096}}, ('file_id',)),
    definition('file_mkdir', '新建文件夹（可为空）。', {'domain': DOMAIN, 'path': STRING}, ('path',)),
    definition('file_move', '在同一个域内移动/重命名：file_id+path 移动文件，folder+to 移动整个文件夹（只改元数据）。', {
        'file_id': STRING, 'path': STRING, 'domain': DOMAIN, 'folder': FOLDER, 'to': STRING}),
    definition('file_delete', '删除文件（file_id），或递归删除文件夹（domain+folder）。', {
        'file_id': STRING, 'domain': DOMAIN, 'folder': FOLDER}),
    definition('file_copy', '复制文件（file_id）或文件夹（from_domain+folder）到 to_domain 的 to_path，可跨域；'
                            '不复制字节（共享内容，任一方修改时才分开），计入目标域配额。'
                            '需要来源读权限和目标写权限；目标已有同名文件时须 overwrite=true。', {
        'file_id': STRING, 'from_domain': DOMAIN, 'folder': FOLDER, 'to_domain': DOMAIN,
        'to_path': {'type': 'string', 'description': '目标路径；以 / 结尾或复制文件夹时表示目标文件夹'},
        'overwrite': {'type': 'boolean', 'default': False}}),
    definition('file_upload_start', '创建可断点续传的上传会话，返回 HTTP upload_url 与短期凭证；'
                                    '通常直接用 $AGENT_BASE_FILE_HUB_CLI put 即可。', {
        'domain': DOMAIN, 'path': STRING, 'size': OFFSET, 'mime': STRING, 'sha256': STRING,
        'idempotency_key': STRING, 'space': LEGACY_SPACE}, ('path', 'size')),
    definition('file_upload_chunk', '按 received 偏移追加 base64 分片（≤1 MiB）；偏移不符返回 409 和 received。'
                                    '大文件改用 upload_url 的 HTTP 数据面。', {
        'upload_id': STRING, 'offset': OFFSET, 'content_base64': CONTENT},
        ('upload_id', 'offset', 'content_base64')),
    definition('file_upload_status', '查询分片上传状态与 received，并重新签发 upload_url 凭证。',
               {'upload_id': STRING}, ('upload_id',)),
    definition('file_upload_commit', '校验 size/sha256 并原子完成上传。', {'upload_id': STRING}, ('upload_id',)),
    definition('file_upload_abort', '中止分片上传并删除暂存内容。', {'upload_id': STRING}, ('upload_id',)),
    definition('file_download_url', '返回带短期凭证、支持 Range 的 HTTP 下载 URL。', {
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


def domain_rows(store, grant):
    from . import scope
    spaces = store.spaces()
    if not scope.domains(store.config):
        # No governance domains yet: the default space is the one file area.
        return [{'domain': row['slug'], 'domain_id': row.get('namespace_id') or row['slug'], 'name': row['name'],
                 'state': 'active', 'home': row['slug'] == 'default', 'rights': ['read', 'write'],
                 'quota_bytes': row['quota_bytes'], 'used_bytes': row['used_bytes'],
                 'file_count': row['file_count']} for row in spaces if row['enabled']]
    usage = {row['namespace_id']: row for row in spaces}
    rows = []
    for item in scope.visible_domains(store.config, grant.get('view')):
        space = usage.get(item['id']) or {}
        rows.append({'domain': item['code'], 'domain_id': item['id'], 'name': item['name'],
                     'state': item['state'], 'home': item['home'], 'rights': item['rights'],
                     'quota_bytes': space.get('quota_bytes'), 'used_bytes': space.get('used_bytes'),
                     'file_count': space.get('file_count')})
    return rows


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
    config = store.config
    right = scope.TOOL_RIGHTS.get(name, 'write')

    def allow(namespace, need=right):
        scope.authorize(config, store, grant, namespace, need, name)

    def located(key='domain', write=right == 'write', need=right):
        selector = scope.locate(config, grant, args, key=key, write=write)
        allow(store.namespace_of(space=selector), need)
        return selector

    def by_file(file_id, need=right):
        allow(store.namespace_of(file_id=file_id), need)
        return file_id

    def by_upload(upload_id):
        allow(store.namespace_of(upload_id=upload_id))
        return upload_id

    if name == 'file_domains':
        return bounded({'domains': domain_rows(store, grant)}, 'domains')
    if name == 'file_list':
        offset = args.get('offset', 0)
        result = store.list_folder(located(), args.get('folder', args.get('prefix', '')), offset,
                                   args.get('limit', 50), args.get('query', ''))
        return bounded(result, 'items', offset)
    if name == 'file_stat':
        if args.get('file_id'):
            return store.stat(file_id=by_file(args['file_id']))
        if not args.get('path'):
            raise FileHubError('Provide file_id or domain+path', 400, 'invalid_file_selector')
        return store.stat(space=located(), path=args['path'])
    if name == 'file_put':
        return store.put(located(), args['path'], decode_content(args['content_base64']),
                         args.get('mime'), args.get('if_match_sha256'), args.get('idempotency_key'),
                         actor, kind)
    if name == 'file_get':
        result = store.read(by_file(args['file_id']), args.get('offset', 0), args.get('max_bytes', 4096),
                            actor=actor, actor_kind=kind)
        result['content_base64'] = base64.b64encode(result.pop('content')).decode('ascii')
        return bounded(result)
    if name == 'file_mkdir':
        return store.make_folder(located(), args['path'], actor, kind)
    if name == 'file_move':
        if args.get('file_id') and args.get('path'):
            return store.move(by_file(args['file_id']), args['path'], actor, kind)
        if args.get('folder') and args.get('to'):
            return store.move_folder(located(), args['folder'], args['to'], actor, kind)
        raise FileHubError('Provide file_id+path or folder+to', 400, 'invalid_file_selector')
    if name == 'file_delete':
        if args.get('file_id'):
            return {'deleted': True, 'file': store.delete(by_file(args['file_id']), actor, kind)}
        if args.get('folder'):
            return {'deleted': True, **store.delete_folder(located(), args['folder'], actor, kind)}
        raise FileHubError('Provide file_id or folder', 400, 'invalid_file_selector')
    if name == 'file_copy':
        target = located('to_domain', write=True, need='write')
        if args.get('file_id'):
            by_file(args['file_id'], 'read')
            return store.copy(target, args.get('to_path', ''), file_id=args['file_id'],
                              overwrite=args.get('overwrite', False), actor=actor, actor_kind=kind)
        if 'folder' not in args:
            raise FileHubError('Provide file_id or folder', 400, 'invalid_file_selector')
        source = located('from_domain', write=False, need='read')
        return store.copy(target, args.get('to_path', ''), source_space=source, source_folder=args['folder'],
                          overwrite=args.get('overwrite', False), actor=actor, actor_kind=kind)
    if name == 'file_upload_start':
        created = store.upload_start(located(), args['path'], args['size'], args.get('mime'),
                                     args.get('sha256'), args.get('idempotency_key'), actor, kind)
        return upload_view(store, created, base_url, actor, kind)
    if name == 'file_upload_chunk':
        return store.upload_chunk(by_upload(args['upload_id']), args['offset'],
                                  decode_content(args['content_base64']), actor)
    if name == 'file_upload_status':
        # Status also refreshes the data-plane URL/credential so a client can
        # resume after this process restarted on a different loopback port.
        return upload_view(store, store.upload_status(by_upload(args['upload_id']), actor),
                           base_url, actor, kind)
    if name == 'file_upload_commit':
        return store.upload_commit(by_upload(args['upload_id']), actor)
    if name == 'file_upload_abort':
        return store.upload_abort(by_upload(args['upload_id']), actor)
    metadata = store.stat(file_id=by_file(args['file_id']))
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
