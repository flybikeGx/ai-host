"""File Hub spaces belong to domain namespaces (docs/McpNamespaceDesign.md §5.1)."""
import base64

import pytest
from fastapi.testclient import TestClient

from agent_base import namespaces as ns
from agent_base.governance.service import Governance
from agent_base.web import create_app
from first_party.file_hub.backend import scope
from first_party.file_hub.backend.filehub import FileHub, FileHubError
from first_party.file_hub.backend.mcp import call

CONTENT = base64.b64encode(b'payload').decode()


@pytest.fixture
def domains(config):
    governance = Governance(config)
    governance.bootstrap(admin_password='fixture-admin-password')
    finance = governance.create_domain('finance', '财务域')
    store = FileHub(config)
    scope.sync(config, store)
    return {'gov': governance, 'hub': store, 'default': governance.store.get_domain_by_code('default')['id'],
            'finance': finance['id']}


def agent_grant(config, domain_id, rights=('read', 'write')):
    principal = ns.Principal('agent', 'repo:fixture', agent='repo', domain_id=domain_id, rights=rights)
    view = ns.view_for(ns.control_store(config), principal, ns.policy_for(config, 'file-hub'))
    return {'actor': 'repo:fixture', 'actor_kind': 'agent', 'view': view}


def test_sync_tags_legacy_spaces_and_creates_one_space_per_domain(config, domains):
    owners = {row['slug']: row['namespace_id'] for row in domains['hub'].spaces()}
    assert owners == {'default': domains['default'], 'finance': domains['finance']}
    audit = [row['action'] for row in domains['hub'].audit_rows(50)]
    assert 'space.namespace' in audit
    # Idempotent: a second pass neither re-tags nor duplicates.
    assert scope.sync(config, domains['hub']) == []
    domains['gov'].create_domain('ops', '运维域')
    assert scope.sync(config, domains['hub']) == ['ops']


def test_enforced_agent_sees_and_writes_only_its_namespace(config, domains):
    config.namespaces = {'enforce': ['file-hub']}
    hub = domains['hub']
    grant = agent_grant(config, domains['finance'])
    listed = call(hub, grant, 'file_domains', {})
    assert [row['domain'] for row in listed['domains']] == ['finance']
    written = call(hub, grant, 'file_put', {'space': 'finance', 'path': 'a.txt', 'content_base64': CONTENT})
    assert call(hub, grant, 'file_stat', {'file_id': written['id']})['path'] == 'a.txt'
    with pytest.raises(FileHubError) as hidden:
        call(hub, grant, 'file_put', {'space': 'default', 'path': 'a.txt', 'content_base64': CONTENT})
    assert (hidden.value.status, hidden.value.code) == (404, 'namespace_not_found')
    outside = hub.put('default', 'secret.txt', b'secret')
    with pytest.raises(FileHubError) as unseen:
        call(hub, grant, 'file_get', {'file_id': outside['id']})
    assert unseen.value.status == 404
    reader = agent_grant(config, domains['finance'], rights=('read',))
    with pytest.raises(FileHubError) as forbidden:
        call(hub, reader, 'file_delete', {'file_id': written['id']})
    assert (forbidden.value.status, forbidden.value.code) == (403, 'namespace_forbidden')
    with pytest.raises(FileHubError) as legacy:
        call(hub, {'actor': 'old', 'actor_kind': 'agent'}, 'file_list', {'space': 'finance'})
    assert legacy.value.code == 'namespace_forbidden'


def test_shadow_mode_allows_but_audits_the_would_be_denial(config, domains):
    hub = domains['hub']
    grant = agent_grant(config, domains['finance'])
    assert {row['domain'] for row in call(hub, grant, 'file_domains', {})['domains']} == {'default', 'finance'}
    call(hub, grant, 'file_put', {'space': 'default', 'path': 'b.txt', 'content_base64': CONTENT})
    denied = [row for row in hub.audit_rows(50) if row['action'] == 'namespace.shadow_deny']
    assert denied and domains['default'] in str(denied[0])


def test_people_are_checked_in_the_domain_that_owns_the_space(config, domains, monkeypatch):
    config.namespaces = {'enforce': ['file-hub']}
    monkeypatch.setenv('AGENT_BASE_ADMIN_PASSWORD', 'fixture-admin-password')
    gov = domains['gov']
    developer = gov.store.get_role_by_name('developer')['id']
    viewer = gov.store.get_role_by_name('viewer')['id']
    user = gov.create_user('mixed', password='mixed-password-123', home_domain_id=domains['default'])
    gov.add_membership(user['id'], domains['default'])
    gov.add_membership(user['id'], domains['finance'])
    gov.grant_role(user['id'], developer, domain_id=domains['default'])
    gov.grant_role(user['id'], viewer, domain_id=domains['finance'])
    outsider = gov.create_user('outsider', password='outsider-password-1', home_domain_id=domains['default'])
    gov.add_membership(outsider['id'], domains['default'])
    gov.grant_role(outsider['id'], developer, domain_id=domains['default'])
    finance_file = domains['hub'].put('finance', 'report.txt', b'numbers')
    app = create_app(config, background=False)
    with TestClient(app) as client:
        assert client.post('/api/auth/login', json={'username': 'mixed',
                                                    'password': 'mixed-password-123'}).status_code == 200
        spaces = {row['slug']: row for row in client.get('/api/files/spaces').json()}
        assert spaces['default']['can_write'] is True and spaces['finance']['can_write'] is False
        put = lambda space: client.put('/api/files/content', params={'space': space, 'path': 'x.txt'},
                                       content=b'x')
        assert put('default').status_code == 200
        refused = put('finance')
        assert refused.status_code == 403 and refused.json()['code'] == 'namespace_forbidden'
        assert client.get(f"/api/files/{finance_file['id']}").status_code == 200

        client.cookies.clear()
        assert client.post('/api/auth/login', json={'username': 'outsider',
                                                    'password': 'outsider-password-1'}).status_code == 200
        assert [row['slug'] for row in client.get('/api/files/spaces').json()] == ['default']
        hidden = client.get(f"/api/files/{finance_file['id']}")
        assert hidden.status_code == 404 and hidden.json()['code'] == 'namespace_not_found'
        assert client.get('/api/files', params={'space': 'finance'}).status_code == 404
