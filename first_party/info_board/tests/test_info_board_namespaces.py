"""Info Board posts belong to namespaces (docs/McpNamespaceDesign.md §5.3).

The real-process test drives the package exactly as a third-party MCP would
be driven: the platform signs a v2 view grant, the package verifies it with
the public key only and receives the namespace registry by push.
"""
import asyncio
import json
import sqlite3
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from agent_base import namespaces as ns
from agent_base.governance.service import Governance
from agent_base.mcp_packages import Installations, load_package
from agent_base.mcp_runtime import PackageRuntime, issue_grant
from agent_base.web import create_app
from first_party._shared.python import namespaces as sdk
from first_party.info_board.backend.mcp import call
from first_party.info_board.backend.store import InfoBoard, InfoBoardError
from first_party.info_board.tests.test_info_board_server import PACKAGE


@pytest.fixture
def domains(config):
    gov = Governance(config)
    gov.bootstrap(admin_password='fixture-admin-password')
    return {'gov': gov, 'default': gov.store.get_domain_by_code('default')['id'],
            'finance': gov.create_domain('finance', '财务域')['id']}


def view(config, principal):
    return ns.view_for(ns.control_store(config), principal, ns.policy_for(config, 'info-board'))


def agent(config, domain_id):
    principal = ns.Principal('agent', 'repo:fin', agent='repo', domain_id=domain_id)
    return {'actor': principal.id, 'kind': 'agent', 'view': view(config, principal)}


def test_existing_posts_become_platform_announcements(tmp_path):
    root = tmp_path / 'board'
    root.mkdir()
    with sqlite3.connect(root / 'info-board.sqlite') as c:
        c.execute('CREATE TABLE posts(id TEXT PRIMARY KEY,title TEXT NOT NULL,body_markdown TEXT NOT NULL,'
                  'tags TEXT NOT NULL,author TEXT NOT NULL,author_kind TEXT NOT NULL,created REAL NOT NULL,'
                  'updated REAL NOT NULL)')
        c.execute("INSERT INTO posts VALUES('old','旧','正文','[]','admin','agent',1,1)")
    assert InfoBoard(root).get('old')['namespace_id'] == sdk.PLATFORM


def test_agents_publish_home_and_read_their_view(config, domains, tmp_path):
    board = InfoBoard(tmp_path / 'board')
    enforce = sdk.Enforcer('enforce')
    other = board.create('默认域', '正文', namespace=domains['default'])
    notice = board.create('公告', '正文', namespace=sdk.PLATFORM)
    finance = agent(config, domains['finance'])
    mine = call(board, finance, 'info_create', {'title': '财务', 'body_markdown': '正文'}, enforcer=enforce)
    assert mine['namespace_id'] == domains['finance']
    listed = {item['id'] for item in call(board, finance, 'info_list', {}, enforcer=enforce)['items']}
    assert listed == {mine['id'], notice['id']}
    with pytest.raises(InfoBoardError) as hidden:
        call(board, finance, 'info_get', {'id': other['id']}, enforcer=enforce)
    assert hidden.value.status == 404
    with pytest.raises(InfoBoardError) as forbidden:
        call(board, finance, 'info_delete', {'id': notice['id']}, enforcer=enforce)
    assert forbidden.value.status == 403
    registry = ns.registry(ns.control_store(config))
    with pytest.raises(InfoBoardError) as unknown:
        call(board, finance, 'info_create', {'title': 'x', 'body_markdown': 'y', 'namespace': 'default'},
             enforcer=enforce, registry=registry)
    assert unknown.value.status == 404

    admin = {'actor': 'admin', 'kind': 'agent',
             'view': view(config, ns.Principal('agent', 'admin', agent='admin'))}
    with pytest.raises(InfoBoardError) as explicit:
        call(board, admin, 'info_create', {'title': '公告', 'body_markdown': '正文'}, enforcer=enforce)
    assert explicit.value.code == 'namespace_required'
    announced = call(board, admin, 'info_create', {'title': '公告', 'body_markdown': '正文',
                                                   'namespace': 'finance'}, enforcer=enforce, registry=registry)
    assert announced['namespace_id'] == domains['finance']


def test_shadow_mode_keeps_legacy_behaviour_and_audits(config, domains, tmp_path):
    board = InfoBoard(tmp_path / 'board')
    seen = []
    shadow = sdk.Enforcer('shadow', on_shadow_deny=seen.append)
    notice = board.create('公告', '正文', namespace=sdk.PLATFORM)
    call(board, agent(config, domains['finance']), 'info_delete', {'id': notice['id']}, enforcer=shadow)
    assert seen and seen[0]['code'] == 'namespace_forbidden'


def test_real_package_verifies_v2_grants_and_receives_the_registry(config, domains):
    config.namespaces = {'enforce': ['info-board']}
    package = load_package(PACKAGE)
    Installations(config.data / 'mcp').install(package)
    runtime = PackageRuntime(config, package)
    status = runtime.ensure()
    try:
        state = ns.sync_state(config).get('info-board', {})
        assert state.get('error') is None and state.get('applied') == ns.registry(ns.control_store(config))['revision']
        principal = ns.Principal('agent', 'repo:fin', agent='repo', domain_id=domains['finance'])
        token = ns.issue_view_grant(config, 'info-board', principal, view(config, principal),
                                    expires=time.time() + 120)
        legacy = issue_grant(runtime.control_token(), actor='repo:old', expires=time.time() + 120)
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        async def exercise(credential):
            async with httpx.AsyncClient(headers={'Authorization': 'Bearer ' + credential},
                                         trust_env=False) as client:
                async with streamable_http_client(status['endpoint'], http_client=client) as streams:
                    async with ClientSession(streams[0], streams[1]) as session:
                        await session.initialize()
                        result = await session.call_tool('info_create', {'title': '财务', 'body_markdown': '正文',
                                                                         'namespace': 'finance'})
                        assert not result.isError, result
                        return json.loads(result.content[0].text)

        created = asyncio.run(exercise(token))
        assert created['namespace_id'] == domains['finance'] and created['author'] == 'repo:fin'
        refused = httpx.post(status['endpoint'], headers={'Authorization': 'Bearer ' + legacy}, json={},
                             trust_env=False)
        assert refused.status_code == 401
    finally:
        runtime.stop()


def test_people_read_only_their_namespaces(config, domains, monkeypatch):
    config.namespaces = {'enforce': ['info-board']}
    gov = domains['gov']
    viewer = gov.store.get_role_by_name('viewer')['id']
    user = gov.create_user('reader', password='reader-password-1', home_domain_id=domains['default'])
    gov.add_membership(user['id'], domains['default'])
    gov.grant_role(user['id'], viewer, domain_id=domains['default'])
    Installations(config.data / 'mcp').install(load_package(PACKAGE))
    monkeypatch.delenv('AGENT_BASE_WEB_TOKEN', raising=False)
    app = create_app(config, background=False)
    board = app.state.info_board
    secret = board.create('财务', '正文', namespace=domains['finance'])
    shared = board.create('公告', '正文', namespace=sdk.PLATFORM)
    with TestClient(app) as client:
        assert client.post('/api/auth/login', json={'username': 'reader',
                                                    'password': 'reader-password-1'}).status_code == 200
        assert [item['id'] for item in client.get('/api/info/posts').json()['items']] == [shared['id']]
        assert client.get(f"/api/info/posts/{secret['id']}").status_code == 404
