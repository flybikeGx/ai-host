import base64
import hashlib
import json
import os
import stat
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from first_party.file_hub.backend.filehub import DEFAULT_QUOTA, GIB, MAX_FILE_SIZE, FileHub, FileHubError
from agent_base.store import Store


@pytest.fixture
def hub(config):
    return FileHub(config)


def error_code(error, code=None, status=None):
    assert isinstance(error.value, FileHubError)
    if code:
        assert error.value.code == code
    if status:
        assert error.value.status == status


def blob_path(hub, metadata):
    return hub.root / 'blobs' / metadata['sha256'][:2] / metadata['sha256']


def test_default_space_permissions_wal_and_explicit_root(config, tmp_path):
    first = FileHub(config)
    default = next(item for item in first.spaces() if item['slug'] == 'default')
    assert default['quota_bytes'] == DEFAULT_QUOTA
    assert default['used_bytes'] == default['reserved_bytes'] == default['file_count'] == 0
    second = FileHub(config)
    assert next(item for item in second.spaces() if item['slug'] == 'default')['id'] == default['id']
    assert first.root == config.data / 'file-hub'
    for directory in (first.root, first.root / 'blobs', first.root / 'uploads'):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(first.db.stat().st_mode) == 0o600
    with first.connection() as conn:
        assert conn.execute('PRAGMA journal_mode=WAL').fetchone()[0].lower() == 'wal'
        assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        assert conn.execute('PRAGMA busy_timeout').fetchone()[0] == 30000
    custom = FileHub(config, tmp_path / 'elsewhere')
    assert custom.root == tmp_path / 'elsewhere'
    assert custom.db.name == 'file-hub.sqlite'


def test_sqlite_sidecar_removed_by_another_connection_is_not_a_storage_error(hub, monkeypatch):
    # Another connection closing removes -wal/-shm between lstat and chmod.
    original = Path.chmod

    def racing_chmod(self, mode, *args, **kwargs):
        if self.name.endswith(('-wal', '-shm')):
            raise FileNotFoundError(str(self))
        return original(self, mode, *args, **kwargs)

    with hub.connection() as conn:  # keeps the sidecars present during the check
        monkeypatch.setattr(Path, 'chmod', racing_chmod)
        assert any(item['slug'] == 'default' for item in hub.spaces())
        monkeypatch.undo()
        conn.execute('SELECT 1')
    monkeypatch.setattr(Path, 'chmod', lambda self, mode, *a, **k: (_ for _ in ()).throw(FileNotFoundError(str(self))))
    with pytest.raises(FileHubError) as error:
        hub.spaces()
    error_code(error, 'storage_error', 500)


@pytest.mark.parametrize('path', [
    '', '/absolute', 'a//b', './a', 'a/.', '..', 'a/../b', 'a/', 'a\\b',
    'a\nb', 'a\x00b', 'C:/absolute', 'a/' + 'b' * 129, 'a' * 513,
])
def test_path_attacks_are_rejected_without_touching_storage(hub, path):
    with pytest.raises(FileHubError) as error:
        hub.put('default', path, b'payload')
    error_code(error, 'invalid_path', 400)
    assert hub.list_files('default')['total'] == 0
    assert str(hub.root) not in str(error.value)


def test_unicode_paths_listing_paging_and_read_slices(hub):
    first = hub.put('default', '资料/ café/报告.txt', '每日结算'.encode(), 'text/plain')
    assert first['path'] == '资料/ café/报告.txt'
    assert first['name'] == '报告.txt'
    assert first['revision'] == 1
    assert hub.stat(space='default', path='资料/ café/报告.txt') == first
    second = hub.put('default', '资料/other.bin', b'abcdef')
    page = hub.list_files('default', prefix='资料/', limit=1)
    assert page['total'] == 2 and page['next_offset'] == 1 and len(page['items']) == 1
    assert hub.list_files('default', query='café')['items'][0]['id'] == first['id']
    assert hub.list_files('default', offset=2)['items'] == []
    result = hub.read(second['id'], offset=2, max_bytes=3)
    assert result == {'file_id': second['id'], 'offset': 2, 'content': b'cde',
                      'next_offset': 5, 'size': 6, 'sha256': second['sha256']}
    assert hub.read(second['id'], offset=5)['content'] == b'f'
    assert hub.read(second['id'], offset=6)['next_offset'] is None
    with pytest.raises(FileHubError):
        hub.read(second['id'], offset=7)
    with pytest.raises(FileHubError):
        hub.read(second['id'], max_bytes=0)
    metadata, fd = hub.open_blob(second['id'])
    assert metadata['id'] == second['id']
    try:
        assert os.read(fd, 6) == b'abcdef'
    finally:
        os.close(fd)


def test_quota_overwrite_reservations_zero_unlimited_and_changes(hub):
    small = hub.save_space({'slug': 'small', 'name': 'Small', 'quota_bytes': 10})
    original = hub.put('small', 'old', b'12345678')
    overwritten = hub.put('small', 'old', b'abcdefgh')
    assert overwritten['revision'] == original['revision'] + 1
    with pytest.raises(FileHubError) as error:
        hub.put('small', 'other', b'123')
    error_code(error, 'quota_exceeded', 413)
    upload = hub.upload_start('small', 'stream', None)
    hub.upload_chunk(upload['id'], 0, b'12')
    with pytest.raises(FileHubError) as error:
        hub.upload_chunk(upload['id'], 2, b'1')
    error_code(error, 'quota_exceeded', 413)
    assert next(item for item in hub.spaces() if item['id'] == small['id'])['reserved_bytes'] == 2
    hub.upload_abort(upload['id'])
    assert hub.put('small', 'other', b'12')['size'] == 2
    with pytest.raises(FileHubError):
        hub.save_space({'quota_bytes': 1}, small['id'])
    unlimited = hub.save_space({'slug': 'unlimited', 'name': 'Unlimited', 'quota_bytes': 0})
    hub.put(unlimited['id'], 'large-logically', b'x' * 100)
    assert next(item for item in hub.spaces() if item['id'] == unlimited['id'])['used_bytes'] == 100
    with pytest.raises(FileHubError) as error:
        hub.upload_start('small', 'too-large', MAX_FILE_SIZE + 1)
    error_code(error, 'file_too_large', 413)


def test_active_declared_upload_reservation_prevents_oversell(hub):
    hub.save_space({'slug': 'reserved', 'name': 'Reserved', 'quota_bytes': 10})
    upload = hub.upload_start('reserved', 'one', 8)
    with pytest.raises(FileHubError) as error:
        hub.put('reserved', 'two', b'123')
    error_code(error, 'quota_exceeded')
    hub.upload_abort(upload['id'])
    assert hub.put('reserved', 'two', b'123')['size'] == 3


def test_concurrent_quota_writes_and_different_paths(config):
    hub = FileHub(config)
    space = hub.save_space({'slug': 'race', 'name': 'Race', 'quota_bytes': 10})
    other = FileHub(config)

    def write(instance, path):
        try:
            return instance.put(space['id'], path, b'123456')
        except FileHubError as error:
            return error

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda item: write(*item), [(hub, 'a'), (other, 'b')]))
    assert sum(isinstance(item, dict) for item in results) == 1
    failure = next(item for item in results if isinstance(item, FileHubError))
    assert failure.code == 'quota_exceeded'
    hub.save_space({'quota_bytes': 0}, space['id'])
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda index: hub.put(space['id'], f'path-{index}', b'shared-race'), range(12)))
    assert len(results) == 12
    assert all(hub.read(item['id'], audit=False)['content'] == b'shared-race' for item in results)
    assert hub.list_files(space['id'], limit=200)['total'] == 13


def test_dedup_if_match_revision_and_idempotency(hub):
    first = hub.put('default', 'a', b'same-content', idempotency_key='put-a')
    second = hub.put('default', 'b', b'same-content')
    assert first['sha256'] == second['sha256']
    assert blob_path(hub, first) == blob_path(hub, second)
    assert len([path for path in (hub.root / 'blobs').glob('*/*') if path.is_file()]) == 1
    repeated = hub.put('default', 'a', b'same-content', idempotency_key='put-a')
    assert repeated == first
    with pytest.raises(FileHubError) as error:
        hub.put('default', 'a', b'different', idempotency_key='put-a')
    error_code(error, 'idempotency_conflict', 409)
    with pytest.raises(FileHubError) as error:
        hub.put('default', 'a', b'new', if_match_sha256='0' * 64)
    error_code(error, 'if_match_mismatch', 409)
    updated = hub.put('default', 'a', b'new', if_match_sha256=first['sha256'])
    assert updated['revision'] == 2 and updated['id'] == first['id']
    other_uploader = hub.put('default', 'a', b'other', idempotency_key='put-a', uploader='agent')
    assert other_uploader['revision'] == 3
    hub.save_space({'enabled': False}, 'default')
    assert hub.put('default', 'a', b'same-content', idempotency_key='put-a') == first
    with pytest.raises(FileHubError):
        hub.put('default', 'disabled', b'no')


def test_move_delete_and_gc_only_unreferenced_blobs(hub):
    first = hub.put('default', 'one', b'shared')
    second = hub.put('default', 'two', b'shared')
    moved = hub.move(first['id'], 'folder/renamed')
    assert moved['path'] == 'folder/renamed' and moved['name'] == 'renamed'
    with pytest.raises(FileHubError) as error:
        hub.move(second['id'], 'folder/renamed')
    error_code(error, 'file_conflict', 409)
    hub.delete(second['id'])
    assert blob_path(hub, first).read_bytes() == b'shared'
    hub.delete(first['id'])
    assert not blob_path(hub, first).exists()
    with pytest.raises(FileHubError):
        hub.stat(file_id=first['id'])


def test_upload_idempotency_order_empty_retry_commit_and_abort(hub):
    sha = hashlib.sha256(b'abcdef').hexdigest()
    upload = hub.upload_start('default', 'chunks/data', 6, sha256=sha, idempotency_key='up')
    assert hub.upload_start('default', 'chunks/data', 6, sha256=sha, idempotency_key='up') == upload
    with pytest.raises(FileHubError) as error:
        hub.upload_start('default', 'chunks/changed', 6, sha256=sha, idempotency_key='up')
    error_code(error, 'idempotency_conflict')
    with pytest.raises(FileHubError) as error:
        hub.upload_chunk(upload['id'], 1, b'x')
    error_code(error, 'upload_offset_mismatch', 409)
    assert error.value.data['received'] == 0
    with pytest.raises(FileHubError) as error:
        hub.upload_status(upload['id'], uploader='someone-else')
    error_code(error, 'upload_not_found', 404)
    assert hub.upload_chunk(upload['id'], 0, b'abc')['received'] == 3
    with pytest.raises(FileHubError):
        hub.upload_chunk(upload['id'], 0, b'')
    assert hub.upload_chunk(upload['id'], 3, b'')['received'] == 3
    hub.upload_chunk(upload['id'], 3, b'def')
    with pytest.raises(FileHubError):
        hub.upload_chunk(upload['id'], 6, b'x')
    metadata = hub.upload_commit(upload['id'])
    assert metadata['size'] == 6 and metadata['sha256'] == sha
    assert not (hub.root / 'uploads' / (upload['id'] + '.part')).exists()
    assert hub.upload_status(upload['id'])['state'] == 'committed'
    with pytest.raises(FileHubError):
        hub.upload_commit(upload['id'])
    aborted = hub.upload_start('default', 'abort', 3)
    hub.upload_chunk(aborted['id'], 0, b'a')
    assert hub.upload_abort(aborted['id'])['state'] == 'aborted'
    assert hub.upload_abort(aborted['id'])['state'] == 'aborted'
    assert not (hub.root / 'uploads' / (aborted['id'] + '.part')).exists()


def test_unknown_length_stream_checksum_and_part_size_corruption(hub):
    content = '未知长度'.encode()
    upload = hub.upload_start('default', 'unknown', None, sha256=hashlib.sha256(content).hexdigest())
    assert upload['size'] == -1
    hub.upload_chunk(upload['id'], 0, content[:3])
    hub.upload_chunk(upload['id'], 3, content[3:])
    metadata = hub.upload_commit(upload['id'])
    assert metadata['size'] == len(content)
    wrong = hub.upload_start('default', 'wrong-sha', None, sha256='0' * 64)
    hub.upload_chunk(wrong['id'], 0, b'actual')
    with pytest.raises(FileHubError) as error:
        hub.upload_commit(wrong['id'])
    error_code(error, 'checksum_mismatch', 409)
    with pytest.raises(FileHubError):
        hub.stat(space='default', path='wrong-sha')
    incomplete = hub.upload_start('default', 'incomplete', 2)
    hub.upload_chunk(incomplete['id'], 0, b'a')
    with pytest.raises(FileHubError) as error:
        hub.upload_commit(incomplete['id'])
    error_code(error, 'upload_incomplete')
    corrupt = hub.upload_start('default', 'corrupt-part', 1)
    hub.upload_chunk(corrupt['id'], 0, b'a')
    part = hub.root / 'uploads' / (corrupt['id'] + '.part')
    with part.open('ab') as stream:
        stream.write(b'b')
    with pytest.raises(FileHubError) as error:
        hub.upload_commit(corrupt['id'])
    error_code(error, 'upload_corrupt')


def test_startup_cleans_stale_uploads_and_orphan_parts(config):
    hub = FileHub(config)
    stale = hub.upload_start('default', 'stale', 100)
    hub.upload_chunk(stale['id'], 0, b'old')
    old = time.time() - 8 * 24 * 60 * 60
    with hub.connection(True) as conn:
        conn.execute('UPDATE uploads SET updated=? WHERE id=?', (old, stale['id']))
    part = hub.root / 'uploads' / (stale['id'] + '.part')
    os.utime(part, (old, old))
    orphan = hub.root / 'uploads' / ('f' * 32 + '.part')
    orphan.write_bytes(b'orphan')
    orphan.chmod(0o600)
    os.utime(orphan, (old, old))
    fresh = hub.upload_start('default', 'fresh', 5)
    reopened = FileHub(config)
    assert reopened.upload_status(stale['id'])['state'] == 'expired'
    assert not part.exists() and not orphan.exists()
    assert reopened.upload_status(fresh['id'])['state'] == 'active'
    assert next(item for item in reopened.spaces() if item['slug'] == 'default')['reserved_bytes'] == 5


def test_blob_size_sha_corruption_and_symlink_rejection(hub):
    metadata = hub.put('default', 'corrupt', b'correct-content')
    path = blob_path(hub, metadata)
    path.write_bytes(b'short')
    with pytest.raises(FileHubError) as error:
        hub.read(metadata['id'])
    error_code(error, 'blob_corrupt', 500)
    with pytest.raises(FileHubError):
        hub.open_blob(metadata['id'])
    repaired = hub.put('default', 'corrupt', b'correct-content')
    path = blob_path(hub, repaired)
    path.write_bytes(b'corrupt-content')
    assert len(b'corrupt-content') == len(b'correct-content')
    with pytest.raises(FileHubError) as error:
        hub.read(repaired['id'], verify_sha256=True)
    error_code(error, 'blob_corrupt')
    path.unlink()
    path.symlink_to(hub.db)
    with pytest.raises(FileHubError) as error:
        hub.read(repaired['id'])
    error_code(error, 'blob_corrupt')
    with pytest.raises(FileHubError):
        hub.open_blob(repaired['id'])


def test_audit_has_all_mutations_but_no_content_tokens_or_absolute_paths(hub):
    secret = b'never-write-this-secret-to-audit'
    metadata = hub.put('default', 'audit/item', secret)
    hub.read(metadata['id'], actor='reader', actor_kind='agent')
    _, downloaded = hub.open_blob(metadata['id'])
    os.close(downloaded)
    hub.move(metadata['id'], 'audit/moved')
    upload = hub.upload_start('default', 'audit/upload', 3)
    hub.upload_chunk(upload['id'], 0, b'abc')
    committed = hub.upload_commit(upload['id'])
    hub.delete(committed['id'])
    aborted = hub.upload_start('default', 'audit/abort', 1)
    hub.upload_abort(aborted['id'])
    token = hub.issue('admin', {'actor': 'local-admin'}, 60)
    rows = hub.audit_rows(1000)
    serialized = json.dumps(rows, ensure_ascii=False)
    actions = {row['action'] for row in rows}
    assert {'space.create', 'file.put', 'file.download', 'file.move', 'file.delete',
            'upload.start', 'upload.chunk', 'upload.commit', 'upload.abort'} <= actions
    assert secret.decode() not in serialized
    assert base64.b64encode(secret).decode() not in serialized
    assert token not in serialized and str(hub.root) not in serialized
    download_rows = [row for row in rows if row['action'] == 'file.download' and row['object_id'] == metadata['id']]
    assert len(download_rows) == 2
    assert 'content' not in serialized


def test_stats_and_space_crud(hub):
    created = hub.save_space({'slug': 'stats', 'name': 'Stats', 'description': 'one', 'quota_bytes': 100},
                             actor='manager', actor_kind='human')
    hub.put(created['slug'], 'a', b'1234')
    upload = hub.upload_start(created['id'], 'b', 6)
    stats = hub.stats()
    item = next(item for item in stats['spaces'] if item['id'] == created['id'])
    assert item['used_bytes'] == 4 and item['reserved_bytes'] == 6 and item['file_count'] == 1
    assert stats['file_count'] == 1 and stats['blob_count'] == 1 and stats['active_uploads'] == 1
    updated = hub.save_space({'description': 'two', 'quota_bytes': 20}, created['id'])
    assert updated['description'] == 'two' and updated['quota_bytes'] == 20
    with pytest.raises(FileHubError) as error:
        hub.save_space({'slug': 'stats', 'name': 'Duplicate'})
    error_code(error, 'space_conflict', 409)
    hub.upload_abort(upload['id'])


def test_grant_expiry_kind_consumption_hashing_and_process(hub, monkeypatch):
    token = hub.issue('agent', {'actor': 'agent-without-binding', 'scope': ['default']}, 60)
    assert hub.grant(token)['actor'] == 'agent-without-binding'
    with hub.connection() as conn:
        stored = conn.execute('SELECT hash,definition FROM grants').fetchall()
    assert token not in json.dumps([dict(row) for row in stored])
    assert stored[0]['hash'] == hashlib.sha256(token.encode()).hexdigest()
    with pytest.raises(FileHubError) as error:
        hub.grant(token, kind='admin')
    error_code(error, 'grant_invalid', 401)
    expired = hub.issue('agent', {'actor': 'expired'}, -1)
    with pytest.raises(FileHubError):
        hub.grant(expired)
    once = hub.issue('bootstrap', {'actor': 'local-admin'}, 60)
    assert hub.grant(once, kind='bootstrap', consume=True)['actor'] == 'local-admin'
    with pytest.raises(FileHubError):
        hub.grant(once, kind='bootstrap')
    monkeypatch.setattr('agent_base.processes.alive', lambda pid, birth: True)
    process = hub.issue('agent', {'actor': 'process', 'pid': 123, 'birth': 456.0}, 60)
    assert hub.grant(process)['pid'] == 123
    monkeypatch.setattr('agent_base.processes.alive', lambda pid, birth: False)
    with pytest.raises(FileHubError) as error:
        hub.grant(process)
    error_code(error, 'grant_forbidden', 403)


def test_grant_run_deadline_cancellation_and_turn_status(config, hub):
    store = Store(config.data)
    run = store.create({'fixture': True})
    store.update(run['id'], status='running', deadline=time.time() + 60)
    token = hub.issue('agent', {'actor': 'runner', 'run_id': run['id']}, 60)
    assert hub.grant(token)['run_id'] == run['id']
    store.update(run['id'], deadline=time.time() - 1)
    with pytest.raises(FileHubError) as error:
        hub.grant(token)
    error_code(error, 'grant_forbidden', 403)
    store.update(run['id'], deadline=time.time() + 60, cancel_requested=1)
    with pytest.raises(FileHubError):
        hub.grant(token)
    store.update(run['id'], cancel_requested=0, status='failed')
    with pytest.raises(FileHubError):
        hub.grant(token)
    now = time.time()
    with store.connection() as conn:
        conn.execute('''
            INSERT INTO conversation_turns(id,conversation_id,client_key,user_text,assistant_text,
                status,created,updated,cancel_requested,root) VALUES('turn','chat','key','','','running',?,?,0,'relative')
        ''', (now, now))
    turn = hub.issue('agent', {'actor': 'chat', 'turn_id': 'turn'}, 60)
    assert hub.grant(turn)['turn_id'] == 'turn'
    with store.connection() as conn:
        conn.execute('UPDATE conversation_turns SET cancel_requested=1 WHERE id=?', ('turn',))
    with pytest.raises(FileHubError):
        hub.grant(turn)
    admin = hub.issue('agent', {'actor': 'admin', 'turn_id': 'turn', 'admin_session': 'session'}, 60)
    assert hub.grant(admin)['admin_session'] == 'session'

def test_ten_gib_boundary_and_declared_size_guard(hub):
    # 10 GiB is the product limit; one extra byte is rejected up front.
    assert MAX_FILE_SIZE == 10 * GIB and DEFAULT_QUOTA == 100 * GIB
    accepted = hub.upload_start('default', 'boundary/ten-gib', MAX_FILE_SIZE)
    assert accepted['size'] == MAX_FILE_SIZE and accepted['received'] == 0
    with pytest.raises(FileHubError) as error:
        hub.upload_start('default', 'boundary/too-big', MAX_FILE_SIZE + 1)
    error_code(error, 'file_too_large', 413)
    assert error.value.data['max_file_bytes'] == MAX_FILE_SIZE
    hub.upload_abort(accepted['id'])
    session = hub.upload_start('default', 'boundary/declared', 4)
    with pytest.raises(FileHubError) as error:
        hub.upload_chunk(session['id'], 0, b'12345')
    error_code(error, 'file_too_large', 413)
    assert hub.upload_status(session['id'])['received'] == 0
    hub.upload_abort(session['id'])


def test_offset_above_four_gib_uses_int64_arithmetic(hub):
    # int64 arithmetic is asserted without allocating a real 5 GiB blob.
    big = 5 * GIB
    space = next(item for item in hub.spaces() if item['slug'] == 'default')
    with hub.connection(True) as conn:
        conn.execute(
            "INSERT INTO files(id,space_id,path,name,mime,size,sha256,revision,"
            "uploader,uploader_kind,created,updated) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ('sparse', space['id'], 'boundary/sparse', 'sparse', 'application/octet-stream',
             big, 'f' * 64, 1, 'fixture', 'agent', time.time(), time.time()))
    # A sparse file keeps the on-disk footprint at a few KB while the recorded
    # and actual size are both 5 GiB, which is what the offset math must handle.
    blob = hub.root / 'blobs' / ('f' * 2) / ('f' * 64)
    blob.parent.mkdir(parents=True, exist_ok=True)
    with blob.open('wb') as stream:
        os.truncate(stream.fileno(), big)
    metadata = hub.stat(file_id='sparse')
    assert metadata['size'] == big > 2 ** 32
    assert hub.read('sparse', offset=big, max_bytes=1)['next_offset'] is None
    with pytest.raises(FileHubError):
        hub.read('sparse', offset=big + 1)


def test_upload_ttl_is_seven_days(hub):
    assert hub.upload_ttl == 7 * 24 * 60 * 60
    upload = hub.upload_start('default', 'ttl/one', 1)
    assert hub.upload_expires_at(upload['id']) - time.time() > 6.9 * 24 * 60 * 60
    hub.upload_abort(upload['id'])
