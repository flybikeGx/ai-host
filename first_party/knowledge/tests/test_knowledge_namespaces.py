"""Knowledge projects belong to domain namespaces (docs/McpNamespaceDesign.md §5.2)."""
import pytest
from fastapi.testclient import TestClient

from agent_base.governance.service import Governance
from agent_base.web import create_app
from first_party.knowledge.backend import scope
from first_party.knowledge.backend.knowledge import Knowledge, KnowledgeError

CANDIDATE = {'title': '规则', 'summary': '摘要', 'body_markdown': '# 规则\n正文。'}


@pytest.fixture
def setup(config):
    gov = Governance(config)
    gov.bootstrap(admin_password='fixture-admin-password')
    default = gov.store.get_domain_by_code('default')['id']
    finance = gov.create_domain('finance', '财务域')['id']
    kb = Knowledge(config)
    legacy = kb.save_namespace({'slug': 'legacy', 'name': '旧项目'})
    scope.sync(config, kb)
    books = kb.save_namespace({'slug': 'books', 'name': '账簿'}, domain_id=finance)
    return {'gov': gov, 'kb': kb, 'default': default, 'finance': finance,
            'legacy': legacy['id'], 'books': books['id']}


def test_legacy_projects_join_the_default_domain(setup):
    domains = setup['kb'].project_domains()
    assert domains == {setup['legacy']: setup['default'], setup['books']: setup['finance']}
    with setup['kb'].connection() as c:
        tagged = c.execute("SELECT object_id FROM audit WHERE action='namespace.domain'").fetchall()
    assert [row[0] for row in tagged] == [setup['legacy']]
    assert scope.sync(setup['kb'].config, setup['kb']) == 0  # idempotent


def test_enforced_grant_keeps_only_projects_in_the_agent_view(config, setup, monkeypatch):
    kb = setup['kb']
    monkeypatch.setattr('agent_base.namespaces._repo_domain', lambda config, repo_id: setup['finance'])
    both = [setup['legacy'], setup['books']]
    definition = {'actor': 'repo:0123456789abcdef', 'read_namespace_ids': both, 'submit_namespace_ids': both,
                  'primary_namespace_id': setup['legacy']}
    shadow = scope.narrow(config, kb, definition, definition['actor'])
    assert shadow['read_namespace_ids'] == both
    with kb.connection() as c:
        audited = c.execute("SELECT data FROM audit WHERE action='namespace.shadow_deny'").fetchall()
    assert audited and setup['legacy'] in audited[-1]['data']

    config.namespaces = {'enforce': ['knowledge']}
    narrowed = scope.narrow(config, kb, definition, definition['actor'])
    assert narrowed['read_namespace_ids'] == [setup['books']]
    assert narrowed['submit_namespace_ids'] == [setup['books']]
    assert narrowed['primary_namespace_id'] == setup['books']
    with pytest.raises(KnowledgeError) as hidden:
        kb.scope(narrowed, setup['legacy'])
    assert hidden.value.status == 404


def test_default_agent_scope_is_its_domain_computed_per_turn(config, setup):
    config.namespaces = {'enforce': 'all'}
    kb = setup['kb']
    later = kb.save_namespace({'slug': 'later', 'name': '新项目'}, domain_id=setup['default'])
    narrowed = scope.narrow(config, kb, {'actor': 'default', 'read_namespace_ids': [setup['books']],
                                         'submit_namespace_ids': []}, 'default')
    # Conversation domain (default here) only, including projects created after the binding.
    assert set(narrowed['read_namespace_ids']) == {setup['legacy'], later['id']}
    assert narrowed['submit_namespace_ids'] == []


def test_people_need_knowledge_rights_in_the_owning_domain(config, setup, monkeypatch):
    config.namespaces = {'enforce': ['knowledge']}
    gov = setup['gov']
    role = {name: gov.store.get_role_by_name(name)['id'] for name in ('domain_admin', 'viewer')}
    editor = gov.create_user('editor', password='editor-password-1', home_domain_id=setup['finance'])
    gov.add_membership(editor['id'], setup['finance'])
    gov.grant_role(editor['id'], role['domain_admin'], domain_id=setup['finance'])
    gov.add_membership(editor['id'], setup['default'])
    gov.grant_role(editor['id'], role['viewer'], domain_id=setup['default'])
    outsider = gov.create_user('outsider', password='outsider-password-1', home_domain_id=setup['default'])
    gov.add_membership(outsider['id'], setup['default'])
    gov.grant_role(outsider['id'], role['viewer'], domain_id=setup['default'])
    monkeypatch.delenv('AGENT_BASE_WEB_TOKEN', raising=False)
    with TestClient(create_app(config, background=False)) as client:
        def login(name, password):
            client.cookies.clear()
            assert client.post('/api/auth/login', json={'username': name, 'password': password}).status_code == 200

        login('editor', 'editor-password-1')
        projects = {row['slug']: row for row in client.get('/api/knowledge/namespaces').json()}
        assert projects['books']['can_review'] and not projects['legacy']['can_write']
        created = client.post('/api/knowledge/documents', json={'namespace': 'books', 'candidate': CANDIDATE})
        assert created.status_code == 200, created.text
        refused = client.post('/api/knowledge/documents', json={'namespace': 'legacy', 'candidate': CANDIDATE})
        assert refused.status_code == 403
        made = client.post('/api/knowledge/namespaces', json={'slug': 'audit', 'name': '审计',
                                                              'domain_id': setup['finance']})
        assert made.status_code == 200 and made.json()['domain_id'] == setup['finance']
        assert client.post('/api/knowledge/namespaces', json={'slug': 'x', 'name': 'X',
                                                              'domain_id': setup['default']}).status_code == 403

        login('outsider', 'outsider-password-1')
        assert [row['slug'] for row in client.get('/api/knowledge/namespaces').json()] == ['legacy']
        document = created.json()['id'] if 'id' in created.json() else created.json()['document_id']
        assert client.get(f'/api/knowledge/documents/{document}').status_code == 404
        assert client.get('/api/knowledge/documents', params={'namespace': 'books'}).status_code == 404
