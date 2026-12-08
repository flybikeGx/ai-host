"""Real MCP + HTTP data-plane transfer tests for the shared File Hub.

The 100 MiB round trip is a real end-to-end transfer through the detached
process: MCP session → interrupted HTTP upload → HEAD resume → commit →
Range download with SHA-256 verification. The 10 GiB ceiling is covered by
boundary tests only, exactly as the issue requires.
"""
import asyncio
import base64
import hashlib
import json
import time

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from first_party.file_hub.backend.filehub import MAX_FILE_SIZE, FileHub, FileHubError
from first_party.file_hub.backend.mcp import TOOLS, call, encoded
from first_party.file_hub.backend.service import FileHubService

MIB = 1024 * 1024


@pytest.fixture
def filehub(config):
    store = FileHub(config)
    service = FileHubService(config)
    try:
        yield store, service
    finally:
        service.stop()


def tool_result(answer):
    assert not answer.isError, answer.content[0].text
    return json.loads(answer.content[0].text)


def block(index):
    """One deterministic MiB, so the upload can stream without buffering."""
    return hashlib.sha256(b'file-hub-block-%d' % index).digest() * (MIB // 32)


def digest_blocks(count):
    value = hashlib.sha256()
    for index in range(count):
        value.update(block(index))
    return value.hexdigest()


async def astream_blocks(start, count):
    for index in range(start, start + count):
        yield block(index)


def test_mcp_schema_base64_chunk_limits_and_response_budget(filehub):
    store, _ = filehub
    tools = {tool['name']: tool for tool in TOOLS}
    grant = {'actor': 'direct-test'}

    assert len(tools) == 15
    assert {'file_upload_start', 'file_download_url', 'file_upload_chunk'} <= set(tools)
    assert tools['file_put']['inputSchema']['properties']['content_base64']['maxLength'] == 1400000
    assert tools['file_upload_chunk']['inputSchema']['properties']['content_base64']['maxLength'] == 1400000
    assert tools['file_get']['inputSchema']['properties']['max_bytes']['maximum'] == 4096

    with pytest.raises(FileHubError) as error:
        call(store, grant, 'file_put', {
            'space': 'default', 'path': 'invalid-base64', 'content_base64': 'not base64!',
        })
    assert (error.value.code, error.value.status) == ('invalid_base64', 400)

    oversized = base64.b64encode(b'x' * (MIB + 1)).decode('ascii')
    assert len(oversized) <= 1400000
    with pytest.raises(FileHubError) as error:
        call(store, grant, 'file_upload_chunk', {
            'upload_id': 'unused', 'offset': 0, 'content_base64': oversized,
        })
    assert (error.value.code, error.value.status) == ('chunk_too_large', 413)

    with pytest.raises(FileHubError) as error:
        call(store, grant, 'file_put', {
            'space': 'default', 'path': 'schema-limit', 'content_base64': 'A' * 1400001,
        })
    assert error.value.code == 'invalid_arguments'

    with pytest.raises(FileHubError) as error:
        call(store, grant, 'file_get', {'file_id': 'unused', 'max_bytes': 4097})
    assert error.value.code == 'invalid_arguments'

    metadata = store.put('default', 'budget.bin', b'z' * 4096)
    result = call(store, grant, 'file_get', {'file_id': metadata['id'], 'max_bytes': 4096})
    assert len(encoded(result)) <= 8000
    assert base64.b64decode(result['content_base64'], validate=True) == b'z' * 4096
    assert result['next_offset'] is None

    with pytest.raises(FileHubError) as error:
        call(store, grant, 'file_upload_start', {
            'space': 'default', 'path': 'ten-gib', 'size': MAX_FILE_SIZE + 1})
    assert (error.value.code, error.value.status) == ('file_too_large', 413)


def test_real_mcp_and_http_transfer_auth_resume_and_restart(filehub):
    store, service = filehub
    first = service.ensure()
    assert service.ensure()['pid'] == first['pid']

    definition = {'actor': 'mcp-test', 'agent_id': 'mcp-test'}
    token = store.issue('agent', definition, 300)
    expired = store.issue('agent', definition, -1)

    async def reject_invalid_requests():
        async with httpx.AsyncClient(trust_env=False, timeout=10) as client:
            for credential in ('wrong-token', expired):
                response = await client.get(
                    first['endpoint'], headers={'Authorization': 'Bearer ' + credential})
                assert response.status_code == 401
                assert response.json()['code'] == 'grant_invalid'
            response = await client.get(first['endpoint'], headers={
                'Authorization': 'Bearer ' + token, 'Origin': 'https://browser.invalid'})
            assert response.status_code == 403
            assert response.json()['code'] == 'forbidden'

    asyncio.run(reject_invalid_requests())

    small_content = b'hello through the real MCP transport'
    chunks = [bytes([index]) * MIB for index in range(10)]
    chunked_sha = hashlib.sha256(b''.join(chunks)).hexdigest()

    async def exercise():
        async with httpx.AsyncClient(
                headers={'Authorization': 'Bearer ' + token}, trust_env=False, timeout=120) as client:
            async with streamable_http_client(first['endpoint'], http_client=client) as streams:
                async with ClientSession(streams[0], streams[1]) as session:
                    await session.initialize()
                    listed = await session.list_tools()
                    assert {tool.name for tool in listed.tools} == {tool['name'] for tool in TOOLS}

                    answer = await session.call_tool('file_put', {
                        'space': 'default', 'path': 'small/hello.bin',
                        'content_base64': base64.b64encode(small_content).decode('ascii'),
                        'mime': 'application/octet-stream'})
                    small = tool_result(answer)
                    answer = await session.call_tool('file_get', {'file_id': small['id']})
                    fetched = tool_result(answer)
                    assert base64.b64decode(fetched['content_base64'], validate=True) == small_content
                    assert len(json.dumps(fetched, ensure_ascii=False, separators=(',', ':'))) <= 8000

                    # MCP chunking stays for compatibility; 10 MiB in ten pieces.
                    answer = await session.call_tool('file_upload_start', {
                        'space': 'default', 'path': 'large/ten-mib.bin', 'size': 10 * MIB,
                        'sha256': chunked_sha})
                    upload = tool_result(answer)
                    assert upload['max_file_bytes'] == MAX_FILE_SIZE
                    for index, chunk in enumerate(chunks):
                        answer = await session.call_tool('file_upload_chunk', {
                            'upload_id': upload['upload_id'], 'offset': index * MIB,
                            'content_base64': base64.b64encode(chunk).decode('ascii')})
                        assert tool_result(answer)['received'] == (index + 1) * MIB
                    answer = await session.call_tool('file_upload_commit',
                                                     {'upload_id': upload['upload_id']})
                    committed = tool_result(answer)
                    assert committed['size'] == 10 * MIB
                    assert committed['sha256'] == chunked_sha
                    return committed['id']

    mcp_file_id = asyncio.run(exercise())
    assert store.stat(file_id=mcp_file_id)['sha256'] == chunked_sha

    restarted = service.restart()
    assert restarted['state'] == 'healthy'
    assert restarted['pid'] != first['pid']
    assert store.stat(file_id=mcp_file_id)['size'] == 10 * MIB


def test_real_100_mib_interrupted_resume_commit_and_range_download(filehub):
    store, service = filehub
    status = service.ensure()
    token = store.issue('agent', {'actor': 'bulk-agent', 'agent_id': 'bulk-agent'}, 600)
    total = 100 * MIB
    expected = digest_blocks(100)

    async def first_leg():
        """Open the session, stream 40 MiB, then abandon it mid-transfer."""
        async with httpx.AsyncClient(
                headers={'Authorization': 'Bearer ' + token}, trust_env=False, timeout=300) as client:
            async with streamable_http_client(status['endpoint'], http_client=client) as streams:
                async with ClientSession(streams[0], streams[1]) as session:
                    await session.initialize()
                    answer = await session.call_tool('file_upload_start', {
                        'space': 'default', 'path': 'bulk/100-mib.bin', 'size': total,
                        'sha256': expected, 'mime': 'application/octet-stream'})
                    upload = tool_result(answer)
                    assert upload['size'] == total and upload['received'] == 0
                    assert upload['upload_url'].endswith('/data/uploads/' + upload['upload_id'])
                    headers = {'Authorization': upload['authorization']}
                    response = await client.put(upload['upload_url'],
                                                headers={**headers, 'Upload-Offset': '0'},
                                                content=astream_blocks(0, 40))
                    assert response.status_code == 200, response.text
                    assert response.json()['received'] == 40 * MIB
                    head = await client.head(upload['upload_url'], headers=headers)
                    assert head.status_code == 200
                    assert head.headers['upload-offset'] == str(40 * MIB)
                    assert head.headers['upload-length'] == str(total)
                    assert head.headers['upload-state'] == 'active'
                    # A stale offset reports the durable offset instead of corrupting.
                    conflict = await client.put(upload['upload_url'],
                                                headers={**headers, 'Upload-Offset': '0'},
                                                content=astream_blocks(0, 1))
                    assert conflict.status_code == 409
                    assert conflict.json()['received'] == 40 * MIB
                    return upload['upload_id']

    upload_id = asyncio.run(first_leg())

    # The detached process restarts on a new loopback port; the session, its
    # staged bytes and the database offsets must survive.
    restarted = service.restart()
    assert restarted['state'] == 'healthy'
    assert restarted['pid'] != status['pid']

    async def second_leg():
        async with httpx.AsyncClient(
                headers={'Authorization': 'Bearer ' + token}, trust_env=False, timeout=300) as client:
            async with streamable_http_client(restarted['endpoint'], http_client=client) as streams:
                async with ClientSession(streams[0], streams[1]) as session:
                    await session.initialize()
                    answer = await session.call_tool('file_upload_status', {'upload_id': upload_id})
                    resumed = tool_result(answer)
                    assert resumed['received'] == 40 * MIB
                    assert resumed['session_expires_at'] > time.time()
                    head = await client.head(resumed['upload_url'],
                                             headers={'Authorization': resumed['authorization']})
                    assert head.headers['upload-offset'] == str(40 * MIB)

                    response = await client.put(
                        resumed['upload_url'],
                        headers={'Authorization': resumed['authorization'],
                                 'Upload-Offset': str(40 * MIB)},
                        content=astream_blocks(40, 60))
                    assert response.status_code == 200, response.text
                    assert response.json()['received'] == total

                    answer = await session.call_tool('file_upload_commit', {'upload_id': upload_id})
                    committed = tool_result(answer)
                    assert committed['size'] == total and committed['sha256'] == expected

                    answer = await session.call_tool('file_download_url',
                                                     {'file_id': committed['id'], 'expires': 300})
                    download = tool_result(answer)
                    assert download['size'] == total and download['sha256'] == expected

                    value = hashlib.sha256()
                    async with client.stream('GET', download['download_url'],
                                             headers={'Authorization': download['authorization']}) as body:
                        assert body.status_code == 200
                        assert body.headers['etag'] == '"' + expected + '"'
                        async for piece in body.aiter_bytes():
                            value.update(piece)
                    assert value.hexdigest() == expected

                    start = 50 * MIB
                    async with client.stream('GET', download['download_url'], headers={
                            'Authorization': download['authorization'],
                            'Range': f'bytes={start}-{start + 1023}'}) as body:
                        assert body.status_code == 206
                        assert body.headers['content-range'] == f'bytes {start}-{start + 1023}/{total}'
                        piece = await body.aread()
                    assert piece == block(50)[:1024]
                    return committed['id'], download['download_url']

    file_id, download_url = asyncio.run(second_leg())
    metadata = store.stat(file_id=file_id)
    assert metadata['size'] == total and metadata['sha256'] == expected
    assert (store.root / 'blobs' / expected[:2] / expected).stat().st_size == total
    assert not list((store.root / 'uploads').glob('*.part'))

    async def reject_foreign_credentials():
        async with httpx.AsyncClient(trust_env=False, timeout=10) as client:
            assert (await client.get(download_url)).status_code == 401
            assert (await client.get(download_url,
                                     headers={'Authorization': 'Bearer wrong'})).status_code == 401
            upload_token = store.issue('upload', {'upload_id': 'other'}, 60)
            assert (await client.get(download_url,
                                     headers={'Authorization': 'Bearer ' + upload_token})).status_code == 401
            file_token = store.issue('file', {'file_id': 'other'}, 60)
            assert (await client.get(download_url,
                                     headers={'Authorization': 'Bearer ' + file_token})).status_code == 403
            session = store.upload_start('default', 'bulk/other.bin', 1)
            other = store.issue('upload', {'upload_id': 'different'}, 60)
            base = download_url.rsplit('/data/', 1)[0]
            assert (await client.put(
                f'{base}/data/uploads/{session["id"]}',
                headers={'Authorization': 'Bearer ' + other, 'Upload-Offset': '0'},
                content=b'x')).status_code == 403
            store.upload_abort(session['id'])

    asyncio.run(reject_foreign_credentials())


def test_data_plane_rejects_writes_beyond_the_declared_size(filehub):
    store, service = filehub
    status = service.ensure()
    token = store.issue('agent', {'actor': 'limit-agent'}, 120)

    async def exercise():
        async with httpx.AsyncClient(
                headers={'Authorization': 'Bearer ' + token}, trust_env=False, timeout=30) as client:
            async with streamable_http_client(status['endpoint'], http_client=client) as streams:
                async with ClientSession(streams[0], streams[1]) as session:
                    await session.initialize()
                    answer = await session.call_tool('file_upload_start', {
                        'space': 'default', 'path': 'limit/one.bin', 'size': 4})
                    upload = tool_result(answer)
                    response = await client.put(
                        upload['upload_url'],
                        headers={'Authorization': upload['authorization'], 'Upload-Offset': '0'},
                        content=b'12345')
                    assert response.status_code == 413
                    assert response.json()['code'] == 'file_too_large'
                    answer = await session.call_tool('file_upload_status',
                                                     {'upload_id': upload['upload_id']})
                    assert tool_result(answer)['received'] == 0
                    await session.call_tool('file_upload_abort', {'upload_id': upload['upload_id']})

    asyncio.run(exercise())
