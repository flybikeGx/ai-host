"""Domains own one file area each; folders organize it; copies share content.

Covers the storage kernel (folders, bulk moves, copy-on-write copies, legacy
space consolidation), the namespace-checked MCP tools, and the Agent's direct
HTTP transfer endpoints used by the ``fh`` shell client.
"""
import base64
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from agent_base import namespaces as ns
from agent_base.governance.service import Governance
from first_party.file_hub.backend import scope
from first_party.file_hub.backend.filehub import FileHub, FileHubError
from first_party.file_hub.backend.mcp import call

CLI = Path(__file__).resolve().parents[1] / 'cli' / 'fh'


@pytest.fixture
def domains(config):
    governance = Governance(config)
    governance.bootstrap(admin_password='fixture-admin-password')
    finance = governance.create_domain('finance', '财务域')
    store = FileHub(config)
    scope.sync(config, store)
    return {'gov': governance, 'hub': store, 'default': governance.store.get_domain_by_code('default')['id'],
            'finance': finance['id']}


def grant_for(config, domain_id=None, agent='repo', rights=('read', 'write')):
    principal = ns.Principal('agent', 'repo:fixture' if agent == 'repo' else agent, agent=agent,
                             domain_id=domain_id, rights=rights)
    view = ns.view_for(ns.control_store(config), principal, ns.policy_for(config, 'file-hub'))
    return {'actor': principal.id, 'actor_kind': 'agent', 'view': view}


def blob_count(hub):
    return sum(1 for path in hub.blobs.rglob('*') if path.is_file())


def test_folder_listing_shows_children_and_empty_folders(config):
    hub = FileHub(config)
    hub.put('default', 'top.txt', b'top')
    hub.put('default', 'reports/2026/q1.txt', b'q1')
    hub.put('default', 'reports/2026/q2.txt', b'q2')
    hub.put('default', 'reports/summary.txt', b'sum')
    hub.make_folder('default', 'empty/inner')
    root = hub.list_folder('default', '')
    assert [row['name'] for row in root['folders']] == ['empty', 'reports']
    assert [row['path'] for row in root['items']] == ['top.txt']
    reports = hub.list_folder('default', 'reports')
    assert [row['path'] for row in reports['folders']] == ['reports/2026']
    assert [row['path'] for row in reports['items']] == ['reports/summary.txt']
    assert [row['name'] for row in hub.list_folder('default', 'empty')['folders']] == ['inner']
    found = hub.list_folder('default', 'reports', query='q')
    assert {row['path'] for row in found['items']} == {'reports/2026/q1.txt', 'reports/2026/q2.txt'}
    with pytest.raises(FileHubError) as missing:
        hub.list_folder('default', 'nowhere')
    assert missing.value.status == 404
    # Deleting the last file keeps its folder visible.
    hub.delete(hub.stat(space='default', path='top.txt')['id'])
    hub.delete(hub.stat(space='default', path='reports/summary.txt')['id'])
    assert [row['name'] for row in hub.list_folder('default', 'reports')['folders']] == ['2026']


def test_move_folder_renames_every_path_and_refuses_conflicts(config):
    hub = FileHub(config)
    first = hub.put('default', 'a/b/x.txt', b'x')
    hub.put('default', 'a/b/b/x.txt', b'nested')
    hub.make_folder('default', 'a/b/empty')
    # Moving a folder up into its parent must not collide with itself.
    moved = hub.move_folder('default', 'a/b', 'a')
    assert moved['files'] == 2
    paths = {row['path'] for row in hub.list_files('default')['items']}
    assert paths == {'a/x.txt', 'a/b/x.txt'}
    assert hub.stat(file_id=first['id'])['path'] == 'a/x.txt'
    assert 'empty' in [row['name'] for row in hub.list_folder('default', 'a')['folders']]
    hub.put('default', 'c/x.txt', b'other')
    with pytest.raises(FileHubError) as clash:
        hub.move_folder('default', 'c', 'a')
    assert (clash.value.status, clash.value.data['conflicts']) == (409, 1)
    with pytest.raises(FileHubError):
        hub.move_folder('default', 'a', 'a/inside')
    renamed = hub.move_folder('default', 'c', 'renamed/c')
    assert renamed['files'] == 1 and hub.stat(space='default', path='renamed/c/x.txt')['size'] == 5


def test_delete_folder_removes_files_and_unreferenced_blobs(config):
    hub = FileHub(config)
    hub.put('default', 'keep.txt', b'shared')
    hub.put('default', 'gone/one.txt', b'shared')
    hub.put('default', 'gone/deep/two.txt', b'only-here')
    before = blob_count(hub)
    result = hub.delete_folder('default', 'gone')
    assert result['files'] == 2
    assert {row['path'] for row in hub.list_files('default')['items']} == {'keep.txt'}
    assert blob_count(hub) == before - 1  # the shared blob is still referenced
    assert any(row['action'] == 'folder.delete' for row in hub.audit_rows(20))


def test_cross_domain_copy_shares_content_until_one_side_changes(config, domains):
    hub = domains['hub']
    source = hub.put('default', 'data/report.pdf', b'v1-content')
    blobs = blob_count(hub)
    copied = hub.copy('finance', 'inbox/', file_id=source['id'])
    assert copied['files'] == 1 and copied['file']['path'] == 'inbox/report.pdf'
    assert copied['file']['sha256'] == source['sha256'] and blob_count(hub) == blobs
    finance = {row['slug']: row for row in hub.spaces()}['finance']
    assert finance['used_bytes'] == len(b'v1-content')
    # Copy on write: changing the copy leaves the source untouched.
    hub.put('finance', 'inbox/report.pdf', b'v2-edited')
    assert hub.read(source['id'])['content'] == b'v1-content'
    assert blob_count(hub) == blobs + 1
    with pytest.raises(FileHubError) as conflict:
        hub.copy('finance', 'inbox/report.pdf', file_id=source['id'])
    assert conflict.value.status == 409
    again = hub.copy('finance', 'inbox/report.pdf', file_id=source['id'], overwrite=True)
    assert again['overwritten'] == 1 and again['file']['revision'] == 3
    assert blob_count(hub) == blobs  # the edited blob lost its last reference


def test_folder_copy_respects_target_quota(config, domains):
    hub = domains['hub']
    hub.put('default', 'set/a.bin', b'a' * 10)
    hub.put('default', 'set/sub/b.bin', b'b' * 10)
    hub.make_folder('default', 'set/empty')
    finance = {row['slug']: row for row in hub.spaces()}['finance']
    hub.save_space({'quota_bytes': 15}, finance['id'])
    with pytest.raises(FileHubError) as quota:
        hub.copy('finance', 'copied', source_space='default', source_folder='set')
    assert quota.value.code == 'quota_exceeded'
    hub.save_space({'quota_bytes': 0}, finance['id'])
    result = hub.copy('finance', 'copied', source_space='default', source_folder='set')
    assert result['files'] == 2
    listing = hub.list_folder('finance', 'copied')
    assert [row['name'] for row in listing['folders']] == ['empty', 'sub']
    with pytest.raises(FileHubError):
        hub.copy('default', 'set/inner', source_space='default', source_folder='set')


def test_extra_space_of_a_domain_becomes_a_folder(config, domains):
    hub = domains['hub']
    legacy = hub.save_space({'slug': 'test1', 'name': 'test1'}, namespace_id=domains['default'])
    stored = hub.put('test1', 'notes/a.txt', b'legacy')
    hub.put('default', 'test1', b'a file already named test1')
    scope.sync(config, hub)
    slugs = {row['slug'] for row in hub.spaces()}
    assert 'test1' not in slugs and {'default', 'finance'} <= slugs
    moved = hub.stat(file_id=stored['id'])
    assert moved['path'] == 'test1-2/notes/a.txt' and moved['space'] == 'default'
    assert moved['revision'] == stored['revision']
    merge = [row for row in hub.audit_rows(50) if row['action'] == 'space.merge']
    assert merge and merge[0]['object_id'] == legacy['id']
    assert scope.sync(config, hub) == []


def test_agent_tools_use_domains_and_check_both_sides_of_a_copy(config, domains):
    config.namespaces = {'enforce': ['file-hub']}
    hub = domains['hub']
    finance_agent = grant_for(config, domains['finance'])
    listed = call(hub, finance_agent, 'file_domains', {})['domains']
    assert [(row['domain'], row['home']) for row in listed] == [('finance', True)]
    content = base64.b64encode(b'agent').decode()
    written = call(hub, finance_agent, 'file_put', {'path': 'out/a.txt', 'content_base64': content})
    assert written['space'] == 'finance'
    call(hub, finance_agent, 'file_mkdir', {'path': 'out/later'})
    tree = call(hub, finance_agent, 'file_list', {'folder': 'out'})
    assert [row['name'] for row in tree['folders']] == ['later'] and tree['items'][0]['path'] == 'out/a.txt'
    # A repo Agent sees only its own domain, so it cannot copy into another one.
    with pytest.raises(FileHubError) as hidden:
        call(hub, finance_agent, 'file_copy', {'file_id': written['id'], 'to_domain': 'default', 'to_path': 'x/'})
    assert hidden.value.code == 'namespace_not_found'
    admin = grant_for(config, agent='admin')
    with pytest.raises(FileHubError) as explicit:
        call(hub, admin, 'file_put', {'path': 'x.txt', 'content_base64': content})
    assert explicit.value.code == 'domain_required'
    copied = call(hub, admin, 'file_copy', {'from_domain': 'finance', 'folder': 'out', 'to_domain': 'default',
                                           'to_path': 'from-finance'})
    assert copied['files'] == 1
    assert call(hub, admin, 'file_stat', {'domain': 'default', 'path': 'from-finance/a.txt'})['size'] == 5
    moved = call(hub, finance_agent, 'file_move', {'folder': 'out', 'to': 'archive/out'})
    assert moved['to'] == 'archive/out'
    deleted = call(hub, finance_agent, 'file_delete', {'folder': 'archive'})
    assert deleted['files'] == 1


def data_client(config, hub):
    from first_party.file_hub.backend.server import application
    (hub.root / 'service-token').write_text('fixture-service-token')
    return TestClient(application(config, None, 'http://testserver'))


def test_agent_streams_files_over_http_without_base64(config, domains):
    config.namespaces = {'enforce': ['file-hub']}
    hub = domains['hub']
    token = 'Bearer ' + hub.issue('agent', grant_for(config, domains['finance']), 600)
    payload = os.urandom(3 * 1024 * 1024 + 7)
    with data_client(config, hub) as client:
        put = client.put('/data/agent/files', params={'path': 'bulk/blob.bin'}, content=payload,
                         headers={'Authorization': token})
        assert put.status_code == 200, put.text
        assert put.json()['sha256'] == hashlib.sha256(payload).hexdigest()
        got = client.get('/data/agent/files', params={'path': 'bulk/blob.bin'}, headers={'Authorization': token})
        assert got.content == payload and got.headers['etag'] == '"' + hashlib.sha256(payload).hexdigest() + '"'
        ranged = client.get('/data/agent/files', params={'path': 'bulk/blob.bin'},
                            headers={'Authorization': token, 'Range': 'bytes=10-19'})
        assert ranged.status_code == 206 and ranged.content == payload[10:20]
        listed = client.post('/data/agent/call', json={'tool': 'file_list', 'arguments': {'folder': 'bulk'}},
                             headers={'Authorization': token})
        assert listed.json()['items'][0]['size'] == len(payload)
        outside = client.put('/data/agent/files', params={'domain': 'default', 'path': 'x.bin'}, content=b'x',
                             headers={'Authorization': token})
        assert outside.status_code == 404 and outside.json()['code'] == 'namespace_not_found'
        assert client.get('/data/agent/files', params={'path': 'bulk/blob.bin'},
                          headers={'Authorization': 'Bearer nope'}).status_code == 401


def test_fh_cli_round_trips_a_directory(config, domains, tmp_path):
    """The shell client against a live File Hub process."""
    from first_party.file_hub.backend.service import FileHubService
    hub = domains['hub']
    status = FileHubService(config).ensure()
    token = 'Bearer ' + hub.issue('agent', grant_for(config, domains['finance']), 600)
    env = {**os.environ, 'AGENT_BASE_FILE_HUB_URL': status['endpoint'].rsplit('/mcp', 1)[0],
           'AGENT_BASE_FILE_HUB_AUTH': token}
    source = tmp_path / 'out'
    (source / 'nested').mkdir(parents=True)
    (source / 'a.txt').write_text('alpha')
    (source / 'nested' / 'b.bin').write_bytes(os.urandom(200_000))

    def fh(*args):
        return subprocess.run([sys.executable, '-I', str(CLI), *args], env=env, capture_output=True,
                              text=True, timeout=60)

    assert fh('put', str(source), 'results/').returncode == 0
    listing = json.loads(fh('--json', 'ls', '-r', 'results').stdout)
    assert {row['path'] for row in listing['files']} == {'results/out/a.txt', 'results/out/nested/b.bin'}
    assert fh('cat', 'results/out/a.txt').stdout == 'alpha'
    target = tmp_path / 'back'
    assert fh('get', 'results/out', str(target)).returncode == 0
    assert (target / 'nested' / 'b.bin').read_bytes() == (source / 'nested' / 'b.bin').read_bytes()
    assert fh('mv', 'results/out', 'results/final').returncode == 0
    assert fh('cp', 'results/final', 'copy').returncode == 0
    assert fh('rm', 'results').returncode == 1  # folders need -r
    assert fh('rm', '-r', 'results').returncode == 0
    remaining = json.loads(fh('--json', 'ls', '-r').stdout)
    assert {row['path'] for row in remaining['files']} == {'copy/a.txt', 'copy/nested/b.bin'}
