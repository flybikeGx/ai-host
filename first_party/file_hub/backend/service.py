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

from agent_base.processes import alive, identity, kill_tree, spawn_options
from agent_base.repositories import installation_lock


class FileHubService:
    def __init__(self, config, root=None):
        self.config = config
        self.root = Path(root) if root is not None else config.data / 'file-hub'
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)

    @property
    def enabled(self):
        """Config switch: ``[file_hub] enabled=false`` disables automatic mount."""
        return bool((getattr(self.config, 'file_hub', None) or {}).get('enabled', True))

    @property
    def data_root(self):
        return self.root

    @property
    def legacy_root(self) -> bool:
        """Only the platform-wide root follows the package installation record.

        A migrated/shared deployment owns a different data root and tracks its
        desired state on the deployment record; a package toggle must not
        silently stop it.
        """
        return self.root == Path(self.config.data) / 'file-hub'

    def _package(self):
        from agent_base.mcp_packages import default_registry
        registry = default_registry(self.config.data)
        return registry, registry.packages.get('file-hub')

    @property
    def package_enabled(self) -> bool:
        if not self.legacy_root:
            return True
        registry, package = self._package()
        return package is None or registry.installation(package).enabled

    def _set_package(self, state: bool) -> None:
        if not self.legacy_root:
            return
        registry, package = self._package()
        if package is None:
            return
        if state:
            if registry.installation(package).installed:
                registry.installations.enable(package)
            else:
                registry.installations.install(package)
        else:
            registry.installations.disable(package)

    def sync_namespaces(self):
        """Keep spaces aligned with domain namespaces; never blocks the service."""
        if not self.legacy_root:
            return []
        try:
            from .scope import sync
            return sync(self.config)
        except Exception:  # noqa: BLE001 - namespace upkeep must not stop file service
            import logging
            logging.getLogger(__name__).warning('File Hub namespace sync failed', exc_info=True)
            return []

    def enable(self):
        """Enable the package record, clear the stop marker and start the service."""
        (self.root / 'disabled').unlink(missing_ok=True)
        self._set_package(True)
        return self.ensure(explicit=True)

    def disable(self):
        """Persist the disabled state, then stop the process; data is kept."""
        self._set_package(False)
        return self.stop()

    def metadata(self):
        try:
            return json.loads((self.root / 'service.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return {}

    def status(self):
        item = self.metadata()
        stopped = (self.root / 'disabled').exists() or not self.package_enabled
        result = {'state': 'disabled' if stopped else 'down',
                  'pid': item.get('pid'), 'birth': item.get('birth'), 'endpoint': item.get('endpoint'),
                  'data_endpoint': item.get('data_endpoint')}
        if stopped or not alive(item.get('pid'), item.get('birth')):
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
        self.sync_namespaces()
        with installation_lock(self.root / 'service.lock', 30):
            if not self.enabled and not explicit:
                raise ValueError('文件中转站已在配置中停用')
            if (self.root / 'disabled').exists() or not self.package_enabled:
                if not explicit:
                    raise ValueError('文件中转站已停用')
                (self.root / 'disabled').unlink(missing_ok=True)
                # ``filehub start`` and ``mcp enable`` are the same lifecycle:
                # an explicit start means the package is installed and enabled.
                self._set_package(True)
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
            from agent_base.engines import runtime_environment
            env = runtime_environment(self.config.runtime, self.root / 'service-home', credential=False)
            argv = [sys.executable, '-m', 'first_party.file_hub.backend.server', '--config', str(self.config.path)]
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
