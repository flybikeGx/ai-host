import hashlib
import time
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from agent_base.governance.auth import issue_token
from agent_base.web import create_app


@pytest.fixture
def local_app(config, monkeypatch):
    monkeypatch.delenv('AGENT_BASE_ADMIN_PASSWORD', raising=False)
    monkeypatch.delenv('AGENT_BASE_WEB_TOKEN', raising=False)
    app = create_app(config, background=False)
    with TestClient(app) as client:
        yield client, app, app.state.filehub


@pytest.fixture
def account_app(config, monkeypatch):
    monkeypatch.setenv('AGENT_BASE_ADMIN_PASSWORD', 'fixture-admin-password')
    monkeypatch.setenv('AGENT_BASE_WEB_TOKEN', 'fixture-legacy-token')
    app = create_app(config, background=False)
    with TestClient(app) as client:
        yield client, app, app.state.filehub


def connect(client, hub):
    ticket = hub.issue('bootstrap', {'actor': 'local-admin'}, 120)
    response = client.post('/api/files/connect', json={'ticket': ticket})
    assert response.status_code == 200
    return response, ticket


def login(client, username, password):
    client.cookies.clear()
    response = client.post('/api/auth/login', json={'username': username, 'password': password})
    assert response.status_code == 200


def grant_role(app, user, name, domain_id=None):
    role = app.state.governance.store.get_role_by_name(name)
    app.state.governance.store.grant_role(user['id'], role['id'], domain_id=domain_id)


def put_raw(client, path='folder/data.bin', content=b'payload', mime='application/octet-stream', **kwargs):
    return client.put('/api/files/content', params={'space': 'default', 'path': path, 'mime': mime},
                      content=content, **kwargs)


def test_anonymous_connect_and_raw_file_crud(local_app):
    client, app, hub = local_app
    status = client.get('/api/files/status')
    assert status.status_code == 200
    assert status.json()['can_read'] is True
    assert status.json()['can_write'] is False
    assert 'endpoint' not in status.json()['service']
    assert status.json()['spaces'] and status.json()['usage']['used_bytes'] == 0
    assert client.get('/api/files', params={'space': 'default'}).status_code == 200
    anonymous_spaces = client.get('/api/files/spaces')
    assert anonymous_spaces.status_code == 200
    assert any(item['slug'] == 'default' for item in anonymous_spaces.json())
    assert put_raw(client).status_code == 401

    connected, ticket = connect(client, hub)
    cookie = connected.headers['set-cookie']
    assert connected.json() == {'connected': True}
    assert 'HttpOnly' in cookie and 'SameSite=strict' in cookie
    assert 'Max-Age=43200' in cookie and 'Path=/api/files' in cookie
    assert client.post('/api/files/connect', json={'ticket': ticket}).status_code == 401
    assert client.get('/api/files/status').json()['can_manage_quota'] is True

    content = 'Unicode payload: 你好'.encode()
    created = put_raw(client, '资料/ café.txt', content, 'text/plain')
    assert created.status_code == 200
    metadata = created.json()
    assert metadata['uploader'] == 'local-admin'
    assert metadata['size'] == len(content)
    assert metadata['sha256'] == hashlib.sha256(content).hexdigest()

    listed = client.get('/api/files', params={
        'space': 'default', 'query': 'café', 'prefix': '资料/', 'offset': 0, 'limit': 10,
    })
    assert listed.status_code == 200
    assert listed.json()['total'] == 1
    assert listed.json()['items'][0]['id'] == metadata['id']
    assert client.get(f"/api/files/{metadata['id']}").json()['path'] == '资料/ café.txt'

    downloaded = client.get(f"/api/files/{metadata['id']}/download")
    assert downloaded.status_code == 200
    assert downloaded.content == content
    assert downloaded.headers['content-type'] == 'application/octet-stream'
    assert downloaded.headers['x-content-type-options'] == 'nosniff'
    assert downloaded.headers['content-disposition'].startswith('attachment;')
    assert "filename*=UTF-8''" + quote(metadata['name'], safe='') in downloaded.headers['content-disposition']

    moved = client.patch(f"/api/files/{metadata['id']}", json={'path': 'moved/renamed.txt'})
    assert moved.status_code == 200 and moved.json()['path'] == 'moved/renamed.txt'
    assert client.get('/api/files', params={'space': 'default', 'prefix': '资料/'}).json()['total'] == 0
    deleted = client.delete(f"/api/files/{metadata['id']}")
    assert deleted.status_code == 200 and deleted.json()['deleted'] is True
    assert client.get(f"/api/files/{metadata['id']}").status_code == 404


def test_generated_local_admin_bearer_authorizes_writes(local_app):
    client, _, hub = local_app
    token = (hub.root / 'admin-token').read_text().strip()
    assert put_raw(client, 'bearer/item.bin', b'ok', headers={'Authorization': 'Bearer wrong'}).status_code == 401
    response = put_raw(client, 'bearer/item.bin', b'ok', headers={'Authorization': 'Bearer ' + token})
    assert response.status_code == 200
    assert response.json()['uploader'] == 'local-admin'


def test_legacy_token_mode_protects_reads_and_accepts_bootstrap_cookie(config, monkeypatch):
    monkeypatch.delenv('AGENT_BASE_ADMIN_PASSWORD', raising=False)
    monkeypatch.setenv('AGENT_BASE_WEB_TOKEN', 'fixture-web-token')
    app = create_app(config, background=False)
    with TestClient(app) as client:
        assert client.get('/api/files', params={'space': 'default'}).status_code == 401
        assert client.get('/api/files', params={'space': 'default'},
                          headers={'Authorization': 'Bearer wrong'}).status_code == 401
        headers = {'Authorization': 'Bearer fixture-web-token'}
        assert client.get('/api/files', params={'space': 'default'}, headers=headers).status_code == 200
        assert put_raw(client, 'token/item', b'ok', headers=headers).status_code == 200
        connect(client, app.state.filehub)
        with TestClient(app) as restored:
            restored.cookies.set('files_admin', client.cookies.get('files_admin'))
            assert restored.get('/api/files', params={'space': 'default'}).status_code == 200
            assert put_raw(restored, 'cookie/item', b'ok').status_code == 200


def test_unknown_length_raw_upload_streams_without_content_length(local_app):
    client, _, hub = local_app
    connect(client, hub)

    def chunks():
        yield b'unknown-'
        yield b'length'

    response = client.put('/api/files/content', params={
        'space': 'default', 'path': 'streams/unknown.bin', 'mime': 'application/octet-stream',
    }, content=chunks())
    assert response.status_code == 200
    assert response.json()['size'] == len(b'unknown-length')
    assert client.get(f"/api/files/{response.json()['id']}/download").content == b'unknown-length'
    assert not list((hub.root / 'uploads').glob('*.part'))


def test_resumable_upload_offsets_commit_abort_and_validation(local_app):
    client, _, hub = local_app
    connect(client, hub)
    created = client.post('/api/files/uploads', json={
        'space': 'default', 'path': 'chunks/item.bin', 'size': 6, 'mime': 'application/octet-stream',
    })
    assert created.status_code == 200
    upload_id = created.json()['upload_id']
    assert created.json()['id'] == upload_id
    assert client.put(f'/api/files/uploads/{upload_id}', content=b'abc').status_code == 400
    conflict = client.put(f'/api/files/uploads/{upload_id}', headers={'Upload-Offset': '1'}, content=b'abc')
    assert conflict.status_code == 409 and conflict.json()['code'] == 'upload_offset_mismatch'
    assert conflict.json()['received'] == 0
    assert client.get(f'/api/files/uploads/{upload_id}').json()['received'] == 0
    first = client.put(f'/api/files/uploads/{upload_id}', headers={'Upload-Offset': '0'}, content=b'abc')
    assert first.status_code == 200 and first.json()['received'] == 3
    second = client.put(f'/api/files/uploads/{upload_id}', headers={'Upload-Offset': '3'}, content=b'def')
    assert second.status_code == 200 and second.json()['received'] == 6
    committed = client.post(f'/api/files/uploads/{upload_id}/commit')
    assert committed.status_code == 200 and committed.json()['sha256'] == hashlib.sha256(b'abcdef').hexdigest()
    assert client.get(f"/api/files/{committed.json()['id']}/download").content == b'abcdef'

    aborted = client.post('/api/files/uploads', json={
        'space': 'default', 'path': 'chunks/aborted.bin', 'size': 2,
    }).json()
    client.put(f"/api/files/uploads/{aborted['upload_id']}", headers={'Upload-Offset': '0'}, content=b'a')
    response = client.delete(f"/api/files/uploads/{aborted['upload_id']}")
    assert response.status_code == 200 and response.json()['state'] == 'aborted'
    assert not (hub.root / 'uploads' / (aborted['upload_id'] + '.part')).exists()


def test_download_ranges_etags_and_corruption_preflight(local_app):
    client, _, hub = local_app
    metadata = hub.put('default', 'ranges/data.bin', b'0123456789')
    url = f"/api/files/{metadata['id']}/download"
    cases = [
        ('bytes=0-9', b'0123456789', 'bytes 0-9/10'),
        ('bytes=3-', b'3456789', 'bytes 3-9/10'),
        ('bytes=2-5', b'2345', 'bytes 2-5/10'),
        ('bytes=-4', b'6789', 'bytes 6-9/10'),
        ('bytes=8-100', b'89', 'bytes 8-9/10'),
    ]
    for value, expected, content_range in cases:
        response = client.get(url, headers={'Range': value})
        assert response.status_code == 206
        assert response.content == expected
        assert response.headers['content-range'] == content_range
        assert response.headers['accept-ranges'] == 'bytes'
    for value in ('bytes=10-', 'bytes=-0', 'bytes=5-2', 'bytes=0-1,3-4', 'items=0-1', 'bytes=abc'):
        response = client.get(url, headers={'Range': value})
        assert response.status_code == 416
        assert response.headers['content-range'] == 'bytes */10'
        assert response.content == b'' or response.json()['code'] == 'range_not_satisfiable'

    full = client.get(url)
    etag = '"' + metadata['sha256'] + '"'
    assert full.headers['etag'] == etag and full.headers['content-length'] == '10'
    cached = client.get(url, headers={'If-None-Match': etag, 'Range': 'bytes=2-5'})
    assert cached.status_code == 304 and cached.content == b''

    blob = hub.root / 'blobs' / metadata['sha256'][:2] / metadata['sha256']
    blob.write_bytes(b'corrupted!')  # same length, different bytes
    # Size still matches, so the default path streams; an explicit SHA-256
    # check catches it and fails before any body is produced.
    assert client.get(url, params={'verify': 'sha256'}).status_code == 500
    assert client.get(url, params={'verify': 'sha256'}).json()['code'] == 'blob_corrupt'
    blob.write_bytes(b'short')
    corrupted = client.get(url)
    assert corrupted.status_code == 500
    assert corrupted.json()['code'] == 'blob_corrupt'
    assert corrupted.content != b'short'


def test_inline_download_allowlist_blocks_html_and_svg(local_app):
    client, _, hub = local_app
    safe = [
        ('image.png', b'png', 'image/png'),
        ('photo.jpg', b'jpg', 'image/jpeg'),
        ('notes.txt', b'plain', 'text/plain'),
        ('document.pdf', b'pdf', 'application/pdf'),
    ]
    for path, content, mime in safe:
        metadata = hub.put('default', path, content, mime)
        response = client.get(f"/api/files/{metadata['id']}/download?inline=1")
        assert response.status_code == 200
        assert response.headers['content-type'].startswith(mime)
        assert response.headers['content-disposition'].startswith('inline;')
        assert response.headers['x-content-type-options'] == 'nosniff'
        assert client.get(f"/api/files/{metadata['id']}/download").headers['content-type'] == 'application/octet-stream'
    for path, mime in [('attack.html', 'text/html'), ('attack.svg', 'image/svg+xml')]:
        metadata = hub.put('default', path, b'<script>alert(1)</script>', mime)
        response = client.get(f"/api/files/{metadata['id']}/download?inline=1")
        assert response.headers['content-type'] == 'application/octet-stream'
        assert response.headers['content-disposition'].startswith('attachment;')
        assert response.headers['x-content-type-options'] == 'nosniff'


def test_quota_traversal_and_interrupted_raw_upload_cleanup(local_app, monkeypatch):
    client, _, hub = local_app
    connect(client, hub)
    default = next(item for item in hub.spaces() if item['slug'] == 'default')
    hub.save_space({'quota_bytes': 5}, default['id'])
    quota = put_raw(client, 'quota/item', b'123456')
    assert quota.status_code == 413
    payload = quota.json()
    assert {'error', 'code', 'status'} <= set(payload)
    assert payload['code'] == 'quota_exceeded' and payload['status'] == 413
    assert payload['quota_bytes'] == 5 and payload['requested_bytes'] == 6
    assert str(hub.root) not in quota.text
    traversal = put_raw(client, '../escape', b'x')
    assert traversal.status_code == 400 and traversal.json()['code'] == 'invalid_path'

    hub.save_space({'quota_bytes': 0}, default['id'])

    def interrupted(*args, **kwargs):
        raise RuntimeError('simulated interrupted upload')

    # Commit is where a dropped connection surfaces last; the handler must abort
    # the session and delete the staging file instead of leaking it.
    monkeypatch.setattr(hub, 'upload_commit', interrupted)
    with pytest.raises(RuntimeError, match='simulated interrupted upload'):
        put_raw(client, 'interrupted/item', b'partial')
    with hub.connection() as conn:
        row = conn.execute("SELECT * FROM uploads WHERE path='interrupted/item'").fetchone()
    assert row['state'] == 'aborted'
    assert not (hub.root / 'uploads' / (row['id'] + '.part')).exists()
    assert client.get('/api/files', params={'space': 'default'}).json()['total'] == 0


def test_governance_role_matrix_and_legacy_token_cannot_bypass(account_app):
    client, app, hub = account_app
    gov = app.state.governance
    domain = gov.store.list_domains()[0]
    viewer = gov.create_user('viewer', password='viewer-password')
    developer = gov.create_user('developer', password='developer-password')
    domain_admin = gov.create_user('domain-admin', password='domain-password')
    grant_role(app, viewer, 'viewer')
    grant_role(app, developer, 'developer')
    grant_role(app, domain_admin, 'domain_admin', domain['id'])
    gov.add_membership(domain_admin['id'], domain['id'])
    protected = hub.put('default', 'accounts/protected.bin', b'protected')

    login(client, 'viewer', 'viewer-password')
    assert client.get('/api/files/status').status_code == 200
    viewer_status = client.get('/api/files/status').json()
    assert 'file.read' in viewer_status['permissions']
    assert viewer_status['can_read'] is True
    assert viewer_status['can_write'] is False
    assert viewer_status['can_delete'] is False
    assert viewer_status['can_manage_quota'] is False
    assert client.get('/api/files/spaces').status_code == 200
    assert put_raw(client, 'accounts/viewer.bin').status_code == 403
    assert client.patch(f"/api/files/{protected['id']}", json={'path': 'accounts/no'}).status_code == 403
    assert client.delete(f"/api/files/{protected['id']}").status_code == 403
    assert client.post('/api/files/spaces', json={'slug': 'viewer-space', 'name': 'Viewer'}).status_code == 403

    login(client, 'developer', 'developer-password')
    created = put_raw(client, 'accounts/developer.bin', b'developer')
    assert created.status_code == 200 and created.json()['uploader'] == developer['id']
    file_id = created.json()['id']
    assert client.patch(f'/api/files/{file_id}', json={'path': 'accounts/moved.bin'}).status_code == 200
    assert client.delete(f'/api/files/{file_id}').status_code == 200
    assert client.post('/api/files/spaces', json={'slug': 'developer-space', 'name': 'Developer'}).status_code == 403

    login(client, 'domain-admin', 'domain-password')
    space = client.post('/api/files/spaces', json={
        'slug': 'domain-space', 'name': 'Domain', 'quota_bytes': 100,
    })
    assert space.status_code == 200
    updated = client.put(f"/api/files/spaces/{space.json()['id']}", json={'quota_bytes': 200})
    assert updated.status_code == 200 and updated.json()['quota_bytes'] == 200
    assert put_raw(client, 'accounts/domain-admin.bin', b'domain').status_code == 200

    service = gov.create_user('service-bot', user_type='service')
    grant_role(app, service, 'service_runner')
    token = client.post('/api/v1/auth/api-key', json={'key': service['api_key']}).json()['token']
    client.cookies.clear()
    service_headers = {'Authorization': 'Bearer ' + token}
    assert client.get('/api/files/status', headers=service_headers).status_code == 403
    assert client.get('/api/files/spaces', headers=service_headers).status_code == 403
    assert put_raw(client, 'accounts/service.bin', headers=service_headers).status_code == 403
    assert client.get('/api/files/spaces', headers={'Authorization': 'Bearer fixture-legacy-token'}).status_code == 401
    assert client.get('/api/files/spaces', headers={'Authorization': 'Bearer unknown'}).status_code == 401

    denied = gov.create_user('denied', password='denied-password')
    grant_role(app, denied, 'developer')
    gov.add_membership(denied['id'], domain['id'])
    gov.grant_permission(denied['id'], 'file.read', effect='deny')
    gov.grant_permission(denied['id'], 'file.read', effect='allow', domain_id=domain['id'])
    login(client, 'denied', 'denied-password')
    assert client.get('/api/files/spaces').status_code == 403
    assert client.get('/api/files/status').status_code == 403


def test_disabled_expired_and_unknown_governance_sessions(account_app):
    client, app, _ = account_app
    gov = app.state.governance
    viewer = gov.create_user('session-viewer', password='viewer-password')
    grant_role(app, viewer, 'viewer')
    login(client, 'session-viewer', 'viewer-password')
    with gov.store.connection() as conn:
        conn.execute('UPDATE browser_sessions SET expires=?', (time.time() - 1,))
    assert client.get('/api/files/spaces').status_code == 401

    login(client, 'session-viewer', 'viewer-password')
    gov.store.update_user(viewer['id'], status='disabled')
    assert client.get('/api/files/spaces').status_code == 401
    unknown = issue_token({'sub': 'missing-user'}, gov._secret, ttl=60)
    expired = issue_token({'sub': viewer['id']}, gov._secret, ttl=-10)
    client.cookies.clear()
    assert client.get('/api/files/spaces', headers={'Authorization': 'Bearer ' + unknown}).status_code == 401
    assert client.get('/api/files/spaces', headers={'Authorization': 'Bearer ' + expired}).status_code == 401


def test_upload_sessions_are_restricted_to_their_uploader(account_app):
    client, app, _ = account_app
    gov = app.state.governance
    first = gov.create_user('upload-owner', password='owner-password')
    second = gov.create_user('upload-other', password='other-password')
    grant_role(app, first, 'developer')
    grant_role(app, second, 'developer')
    owner = {'Authorization': 'Bearer ' + gov.login('upload-owner', 'owner-password')['token']}
    other = {'Authorization': 'Bearer ' + gov.login('upload-other', 'other-password')['token']}
    created = client.post('/api/files/uploads', headers=owner, json={
        'space': 'default', 'path': 'accounts/owned.bin', 'size': 3,
    }).json()
    upload_id = created['upload_id']
    assert client.get(f'/api/files/uploads/{upload_id}', headers=other).status_code == 404
    assert client.put(f'/api/files/uploads/{upload_id}', headers={**other, 'Upload-Offset': '0'},
                      content=b'abc').status_code == 404
    assert client.post(f'/api/files/uploads/{upload_id}/commit', headers=other).status_code == 404
    assert client.delete(f'/api/files/uploads/{upload_id}', headers=other).status_code == 404
    assert client.put(f'/api/files/uploads/{upload_id}', headers={**owner, 'Upload-Offset': '0'},
                      content=b'abc').status_code == 200
    assert client.post(f'/api/files/uploads/{upload_id}/commit', headers=owner).status_code == 200


def test_upload_head_offset_and_single_shot_limit(local_app):
    client, _, hub = local_app
    connect(client, hub)
    created = client.post('/api/files/uploads', json={
        'space': 'default', 'path': 'head/item.bin', 'size': 5}).json()
    upload_id = created['upload_id']
    head = client.head(f'/api/files/uploads/{upload_id}')
    assert head.status_code == 200
    assert head.headers['upload-offset'] == '0'
    assert head.headers['upload-length'] == '5'
    assert head.headers['upload-state'] == 'active'
    assert client.put(f'/api/files/uploads/{upload_id}',
                      headers={'Upload-Offset': '0'}, content=b'abc').status_code == 200
    assert client.head(f'/api/files/uploads/{upload_id}').headers['upload-offset'] == '3'
    assert client.delete(f'/api/files/uploads/{upload_id}').status_code == 200
    assert not list((hub.root / 'uploads').glob('*.part'))
    too_big = client.put('/api/files/content', params={
        'space': 'default', 'path': 'head/large.bin'},
        content=b'x' * (32 * 1024 * 1024 + 1))
    assert too_big.status_code == 413
    assert too_big.json()['code'] == 'file_too_large'
    assert not list((hub.root / 'uploads').glob('*.part'))


def test_range_above_four_gib_and_content_range(local_app):
    client, _, hub = local_app
    # A sparse 5 GiB blob keeps the fixture tiny while the offset math is real.
    big = 5 * 1024 ** 3
    sha = 'a' * 64
    space = next(item for item in hub.spaces() if item['slug'] == 'default')
    import time
    with hub.connection(True) as conn:
        conn.execute(
            "INSERT INTO files(id,space_id,path,name,mime,size,sha256,revision,"
            "uploader,uploader_kind,created,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ('sparse', space['id'], 'ranges/sparse.bin', 'sparse.bin',
             'application/octet-stream', big, sha, 1, 'fixture', 'human', time.time(), time.time()))
    blob = hub.root / 'blobs' / sha[:2] / sha
    blob.parent.mkdir(parents=True, exist_ok=True)
    with blob.open('wb') as stream:
        import os
        os.truncate(stream.fileno(), big)
        stream.seek(big - 4)
        stream.write(b'tail')
    response = client.get('/api/files/sparse/download',
                          headers={'Range': f'bytes={big - 4}-'})
    assert response.status_code == 206
    assert response.content == b'tail'
    assert response.headers['content-range'] == f'bytes {big - 4}-{big - 1}/{big}'
    assert response.headers['etag'] == '"' + sha + '"'
    stale = client.get('/api/files/sparse/download', headers={'Range': f'bytes={big}-'})
    assert stale.status_code == 416
    assert stale.headers['content-range'] == f'bytes */{big}'


def test_concurrent_upload_sessions_never_oversell_the_quota(local_app):
    client, _, hub = local_app
    connect(client, hub)
    default = next(item for item in hub.spaces() if item['slug'] == 'default')
    hub.save_space({'quota_bytes': 10}, default['id'])
    first = client.post('/api/files/uploads', json={
        'space': 'default', 'path': 'concurrent/one', 'size': 8})
    assert first.status_code == 200
    second = client.post('/api/files/uploads', json={
        'space': 'default', 'path': 'concurrent/two', 'size': 8})
    assert second.status_code == 413
    assert second.json()['code'] == 'quota_exceeded'
    hub.save_space({'quota_bytes': 0}, default['id'])


def test_files_page_serves_the_spa_shell_for_the_human_api(local_app):
    client, app, hub = local_app
    page = client.get('/files')
    assert page.status_code == 200
    assert page.headers['cache-control'] == 'no-cache'
    assert '<div id="root">' in page.text
    # The console is a thin client over the documented permission envelope.
    status = client.get('/api/files/status').json()
    assert {'can_read', 'can_write', 'can_delete', 'can_manage_quota'} <= set(status)
    assert {'name', 'slug', 'used_bytes', 'reserved_bytes', 'quota_bytes', 'file_count'} <= set(status['spaces'][0])
