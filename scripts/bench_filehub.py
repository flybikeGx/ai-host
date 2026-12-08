"""Measure File Hub throughput and folder-operation latency on this machine.

Runs against a throwaway data directory and a real detached File Hub process:

* Agent data plane (what ``fh put/get`` uses): one streamed HTTP PUT and GET of
  ``--size`` MiB over loopback, then the same transfer through the legacy MCP
  base64 path (``file_upload_chunk`` in 1 MiB pieces) for comparison.
* Metadata: a folder of ``--files`` files is listed, moved, copied to another
  domain space and deleted. Rows are seeded directly so the timing covers the
  folder operations themselves, not the seeding.

Usage: .venv/bin/python scripts/bench_filehub.py [--size 1024] [--files 10000]
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import json
import os
import sys
import tempfile
import time
import uuid
from pathlib import Path
from urllib.parse import urlencode, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'src'))

from agent_base.config import Config  # noqa: E402
from first_party.file_hub.backend.filehub import FileHub  # noqa: E402
from first_party.file_hub.backend.mcp import call  # noqa: E402
from first_party.file_hub.backend.service import FileHubService  # noqa: E402

MIB = 1024 * 1024


def timed(label, work, results, size=None):
    start = time.perf_counter()
    value = work()
    elapsed = time.perf_counter() - start
    rate = f'{size / MIB / elapsed:8.0f} MiB/s' if size else ''
    results.append((label, elapsed, rate))
    print(f'  {label:<44} {elapsed:8.3f} s  {rate}', flush=True)
    return value


def make_source(path, size):
    block = os.urandom(MIB)
    digest = hashlib.sha256()
    with open(path, 'wb') as handle:
        for _ in range(size // MIB):
            handle.write(block)
            digest.update(block)
    return digest.hexdigest()


def http_put(base, auth, local, remote, size):
    url = urlsplit(base)
    conn = http.client.HTTPConnection(url.hostname, url.port, timeout=600)
    conn.putrequest('PUT', '/data/agent/files?' + urlencode({'path': remote}))
    conn.putheader('Authorization', auth)
    conn.putheader('Content-Length', str(size))
    conn.endheaders()
    with open(local, 'rb') as handle:
        for block in iter(lambda: handle.read(MIB), b''):
            conn.send(block)
    response = conn.getresponse()
    body = json.loads(response.read())
    conn.close()
    if response.status != 200:
        raise SystemExit(f'PUT failed: {body}')
    return body


def http_get(base, auth, remote, local):
    url = urlsplit(base)
    conn = http.client.HTTPConnection(url.hostname, url.port, timeout=600)
    conn.request('GET', '/data/agent/files?' + urlencode({'path': remote}), headers={'Authorization': auth})
    response = conn.getresponse()
    digest = hashlib.sha256()
    with open(local, 'wb') as handle:
        for block in iter(lambda: response.read(MIB), b''):
            handle.write(block)
            digest.update(block)
    conn.close()
    return digest.hexdigest()


def seed(hub, space_id, folder, count):
    """Insert ``count`` file rows that share one blob, in one transaction."""
    blob = hub.put(space_id, '_seed/blob.bin', b'x' * 1024)
    now = time.time()
    with hub.connection(True) as c:
        c.executemany(
            'INSERT INTO files(id,space_id,path,name,mime,size,sha256,revision,uploader,uploader_kind,created,updated)'
            ' VALUES(?,?,?,?,?,?,?,1,?,?,?,?)',
            [(uuid.uuid4().hex, space_id, f'{folder}/sub{index % 50:02d}/file{index:06d}.bin',
              f'file{index:06d}.bin', 'application/octet-stream', 1024, blob['sha256'], 'bench', 'agent', now, now)
             for index in range(count)])


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--size', type=int, default=1024, help='transfer size in MiB')
    parser.add_argument('--base64-size', type=int, default=128, help='MiB sent through the MCP base64 path')
    parser.add_argument('--files', type=int, default=10000, help='files in the benchmark folder')
    args = parser.parse_args()
    results = []
    with tempfile.TemporaryDirectory(prefix='filehub-bench-') as temp:
        temp = Path(temp)
        config_file = temp / 'config.toml'
        config_file.write_text('[storage]\nroot="data"\n[runtime]\nengine="dsh"\ncommand=["true"]\n'
                               'model="bench-model"\neffort="high"\n')
        config = Config.load(config_file)
        hub = FileHub(config)
        service = FileHubService(config)
        status = service.ensure()
        base = status['endpoint'].rsplit('/mcp', 1)[0]
        grant = {'actor': 'bench', 'actor_kind': 'agent'}
        auth = 'Bearer ' + hub.issue('agent', grant, 3600)
        try:
            size = args.size * MIB
            print(f'Transfer ({args.size} MiB, loopback, {sys.platform}):')
            source = temp / 'source.bin'
            expected = make_source(source, size)
            uploaded = timed('fh put  (HTTP stream, server hashes inline)',
                             lambda: http_put(base, auth, source, 'bench/big.bin', size), results, size)
            assert uploaded['sha256'] == expected
            got = timed('fh get  (HTTP stream + client SHA-256)',
                        lambda: http_get(base, auth, 'bench/big.bin', temp / 'back.bin'), results, size)
            assert got == expected
            small = args.base64_size * MIB

            def base64_upload():
                created = call(hub, grant, 'file_upload_start', {'path': 'bench/b64.bin', 'size': small})
                with open(source, 'rb') as handle:
                    for offset in range(0, small, MIB):
                        call(hub, grant, 'file_upload_chunk', {
                            'upload_id': created['upload_id'], 'offset': offset,
                            'content_base64': base64.b64encode(handle.read(MIB)).decode()})
                return call(hub, grant, 'file_upload_commit', {'upload_id': created['upload_id']})
            timed(f'MCP base64 chunks ({args.base64_size} MiB, no network)', base64_upload, results, small)

            print(f'\nFolder operations ({args.files} files in 50 subfolders):')
            spaces = {row['slug']: row for row in hub.spaces()}
            other = hub.save_space({'slug': 'bench-other', 'name': 'other'})
            timed('seed rows (one transaction)', lambda: seed(hub, spaces['default']['id'], 'big', args.files), results)
            timed('list folder root of big/ (50 subfolders)',
                  lambda: hub.list_folder('default', 'big', 0, 50), results)
            timed('list one subfolder, first page',
                  lambda: hub.list_folder('default', 'big/sub07', 0, 50), results)
            timed('search below big/ ("file0099")',
                  lambda: hub.list_folder('default', 'big', 0, 50, 'file0099'), results)
            timed('move folder big/ -> moved/big/',
                  lambda: hub.move_folder('default', 'big', 'moved/big'), results)
            timed('copy folder to another domain space',
                  lambda: hub.copy(other['id'], 'copied', source_space='default', source_folder='moved/big'), results)
            timed('delete folder (source)', lambda: hub.delete_folder('default', 'moved'), results)
        finally:
            service.stop()
    print('\nNo bytes are copied by move/copy: content is shared and immutable (copy on write).')


if __name__ == '__main__':
    main()
