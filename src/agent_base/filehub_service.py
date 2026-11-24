"""One detached File Hub process shared by every execution entry.

The MCP control plane and the HTTP data plane live in the same process, so a
single instance owns the database, the blob store and all upload sessions.
"""
import json
import secrets
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import psutil

from .processes import alive, identity, kill_tree, spawn_options
from .repositories import installation_lock


class FileHubService:
    def __init__(self, config, root=None):
        self.config = config
        self.root = Path(root) if root is not None else config.data / 'file-hub'
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)

    @property
    def enabled(self):
        return bool((getattr(self.config, 'file_hub', None) or {}).get('enabled', True))

    @property
    def data_root(self):
        return self.root

    def metadata(self):
        try:
            return json.loads((self.root / 'service.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {}

    def status(self):
        item = self.metadata()
        result = {'state': 'disabled' if (self.root / 'disabled').exists() else 'down',
                  'pid': item.get('pid'), 'birth': item.get('birth'), 'endpoint': item.get('endpoint'),
                  'data_endpoint': item.get('data_endpoint')}
        if not alive(item.get('pid'), item.get('birth')):
            return result
        result['state'] = 'unhealthy'
        try:
            parsed = urlsplit(item['endpoint'])
            if parsed.scheme != 'http' or parsed.hostname not in {'127.0.0.1', 'localhost', '::1'}:
                return result
            with httpx.Client(timeout=.8, trust_env=False) as client:
                response = client.get(item['endpoint'].removesuffix('/mcp') + '/health', headers={
                    'Authorization': 'Bearer ' + (self.root / 'service-token').read_text().strip()})
                response.raise_for_status()
                health = response.json()
                if health['pid'] == item['pid']:
                    result.update(state='healthy', stats=health['stats'])
        except (OSError, ValueError, KeyError, httpx.HTTPError):
            pass
        return result

    def ensure(self, explicit=False):
        with installation_lock(self.root / 'service.lock', 30):
            if not self.enabled and not explicit:
                raise ValueError('文件中转站已在配置中停用')
            if (self.root / 'disabled').exists():
                if not explicit:
                    raise ValueError('文件中转站已停用')
                (self.root / 'disabled').unlink()
            status = self.status()
            if status['state'] == 'healthy':
                return status
            if alive(status.get('pid'), status.get('birth')):
                raise ValueError('文件中转站健康异常，请检查后显式重启')
            token_file = self.root / 'service-token'
            if not token_file.exists():
                token_file.write_text(secrets.token_urlsafe(32), encoding='utf-8')
                token_file.chmod(0o600)
            (self.root / 'service.json').unlink(missing_ok=True)
            from .engines import runtime_environment
            env = runtime_environment(self.config.runtime, self.root / 'service-home', credential=False)
            argv = [sys.executable, '-m', 'agent_base.filehub_server', '--config', str(self.config.path)]
            if self.root != self.config.data / 'file-hub':
                argv += ['--data', str(self.root)]
            with (self.root / 'service.log').open('ab') as log:
                child = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                         env=env, **spawn_options())
            birth = identity(child.pid)
            until = time.monotonic() + 15
            while time.monotonic() < until and alive(child.pid, birth):
                status = self.status()
                if status['state'] == 'healthy':
                    return status
                time.sleep(.1)
            kill_tree(child.pid, birth)
            raise ValueError('文件中转站启动失败，检查 file-hub/service.log')

    def start(self):
        return self.ensure(explicit=True)

    def stop(self):
        with installation_lock(self.root / 'service.lock', 30):
            (self.root / 'disabled').touch()
            item = self.metadata()
            if alive(item.get('pid'), item.get('birth')):
                try:
                    process = psutil.Process(item['pid'])
                    process.terminate()
                    process.wait(timeout=5)
                except psutil.NoSuchProcess:
                    pass
                except psutil.TimeoutExpired:
                    kill_tree(item['pid'], item.get('birth'))
            (self.root / 'service.json').unlink(missing_ok=True)
        return self.status()

    def restart(self):
        self.stop()
        return self.start()
