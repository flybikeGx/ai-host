"""Per-job execution isolation.

The host engine (dsh/codeagent) is the platform's trusted runtime; every
repo-authored command a job executes (git, uv, installation steps, completion
checks) runs through a :class:`Sandbox`. Two backends:

- :class:`ProcessSandbox` — process-group isolation, the pre-sandbox behaviour.
  Always available on every platform; it cannot enforce a network namespace,
  a read-only root or a non-root uid, and documents that.
- :class:`ContainerSandbox` — Linux-only; wraps podman/docker/nerdctl so each
  job command runs in its own container with a non-root user, a read-only root
  filesystem, a private network namespace (``none`` by default = offline), and
  resource limits (memory/cpu/pids). Everything the job may write is mounted
  explicitly read-write; the host root and other jobs are not reachable.

Selection comes from the ``[sandbox]`` config section. ``engine = "auto"`` (the
default) prefers the container backend only when a runtime is present AND an
image is configured, so an unconfigured host keeps the previous behaviour. The
whole engine can be moved into the same sandbox with ``isolate_engine = true``
for full job-in-a-container isolation (requires an image that contains the
agent runtime, and ``network = "internal"`` so it can reach the intranet LLM
gateway; the container image is out of scope for the host-side base).
"""
from __future__ import annotations

import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from .processes import run_process

CONTAINER_RUNTIMES = ("podman", "docker", "nerdctl")


def find_runtime(preferred: str | None = None) -> str | None:
    """Locate a container runtime executable, honouring an explicit preference."""
    names = ([preferred] if preferred else []) + [name for name in CONTAINER_RUNTIMES if name != preferred]
    for name in names:
        if name and (path := shutil.which(name)):
            return path
    return None


def container_available(preferred: str | None = None) -> bool:
    """Containers only exist on Linux; a runtime must be on PATH."""
    return sys.platform == "linux" and find_runtime(preferred) is not None


class Sandbox:
    """Drop-in replacement for :func:`agent_base.processes.run_process`."""

    def run(self, argv, *, cwd, env, output, error, deadline, cancelled,
            input_file=None, on_started=None, on_poll=None) -> int:
        raise NotImplementedError


class ProcessSandbox(Sandbox):
    """Process-group isolation only (the historical behaviour)."""

    def run(self, argv, *, cwd, env, output, error, deadline, cancelled,
            input_file=None, on_started=None, on_poll=None) -> int:
        return run_process(argv, cwd=cwd, env=env, output=output, error=error,
                           deadline=deadline, cancelled=cancelled, input_file=input_file,
                           on_started=on_started, on_poll=on_poll, isolate=True)


class ContainerSandbox(Sandbox):
    """Run each job command in a throwaway container (Linux container runtime)."""

    def __init__(self, runtime: str, *, image: str, user: str = "1000:1000",
                 network: str = "none", internal_network: str | None = None,
                 memory: str = "512m", cpus: str = "1.0", pids_limit: int = 256,
                 tmpfs_size: str = "64m", mounts: dict[str, str] | None = None,
                 run_id: str = ""):
        self.runtime = runtime
        self.image = image
        self.user = user
        self.network = network
        self.internal_network = internal_network
        self.memory = memory
        self.cpus = cpus
        self.pids_limit = pids_limit
        self.tmpfs_size = tmpfs_size
        self.mounts = dict(mounts or {})
        self.run_id = run_id

    def _network_flag(self) -> str:
        if self.network == "internal":
            return self.internal_network or "internal"
        if self.network == "host":
            return "host"
        return "none"

    def _name(self, label: str) -> str:
        stem = re.sub(r"[^A-Za-z0-9_.-]", "-", label or "command") or "command"
        return f"agent-base-{stem[:24]}-{secrets.token_hex(4)}"

    def _volume_args(self) -> list[str]:
        args: list[str] = []
        for host, container in self.mounts.items():
            args += ["--volume", f"{host}:{container}:rw"]
        return args

    def _env_file(self, env: dict) -> Path | None:
        if not env:
            return None
        file = Path(tempfile.gettempdir()) / f"agent-base-sandbox-{secrets.token_hex(6)}.env"
        file.write_text("".join(f"{key}={value}\n" for key, value in env.items()), encoding="utf-8")
        file.chmod(0o600)
        return file

    def run(self, argv, *, cwd, env, output, error, deadline, cancelled,
            input_file=None, on_started=None, on_poll=None) -> int:
        name = self._name(str(cwd.name))
        env_file = self._env_file(env)
        container_argv = [
            self.runtime, "run", "--rm", "--name", name,
            "--user", self.user,
            "--read-only",
            "--tmpfs", f"/tmp:rw,size={self.tmpfs_size}",
            "--network", self._network_flag(),
            "--memory", self.memory, "--memory-swap", self.memory,
            "--cpus", self.cpus, "--pids-limit", str(self.pids_limit),
            "--workdir", str(cwd),
            *self._volume_args(),
        ]
        if env_file:
            container_argv += ["--env-file", str(env_file)]
        if input_file is not None:
            container_argv.append("-i")
        container_argv += [self.image, *argv]
        try:
            return run_process(container_argv, cwd=cwd, env=env, output=output, error=error,
                               deadline=deadline, cancelled=cancelled, input_file=input_file,
                               on_started=on_started, on_poll=on_poll, isolate=True)
        finally:
            # --rm removes the container on a clean exit; a cancel/timeout SIGKILL
            # can leave it behind. Best-effort cleanup by the deterministic name.
            if env_file:
                try:
                    env_file.unlink(missing_ok=True)
                except OSError:
                    pass
            subprocess.run([self.runtime, "rm", "-f", name], capture_output=True, timeout=15,
                           stdin=subprocess.DEVNULL)


def _validate_mounts(mounts: dict[str, str]) -> dict[str, str]:
    result = {}
    for host, container in (mounts or {}).items():
        if not isinstance(host, str) or not isinstance(container, str) or not host or not container:
            raise ValueError("sandbox mounts 必须是 host->container 路径映射")
        host_path = Path(host).expanduser().resolve()
        container_path = Path(container)
        if not container_path.is_absolute():
            raise ValueError(f"sandbox 容器内挂载点必须是绝对路径：{container}")
        result[str(host_path)] = str(container_path)
    return result


def _container_backend(settings: dict, *, run_id: str, mounts: list[Path] | None, preferred: str | None) -> ContainerSandbox:
    host_mounts = [Path(p).expanduser().resolve() for p in (mounts or []) if p]
    return ContainerSandbox(find_runtime(preferred), image=settings["image"],
                            user=settings.get("user", "1000:1000"),
                            network=settings.get("network", "none"),
                            internal_network=settings.get("internal_network"),
                            memory=settings.get("memory", "512m"),
                            cpus=settings.get("cpus", "1.0"),
                            pids_limit=settings.get("pids_limit", 256),
                            tmpfs_size=settings.get("tmpfs_size", "64m"),
                            mounts=_validate_mounts({str(p): str(p) for p in dict.fromkeys(host_mounts)}),
                            run_id=run_id)


def build_sandbox(config, *, run_id: str = "", mounts: list[Path] | None = None) -> Sandbox:
    """Instantiate the sandbox selected by ``[sandbox]`` config.

    ``mounts`` are host directories bind-mounted read-write at the same absolute
    path inside the container (the job root and its temporary workspace). The
    container root is read-only; only these mounts are writable.
    """
    settings = getattr(config, "sandbox", {}) or {}
    engine = settings.get("engine", "auto")
    preferred = settings.get("runtime", "auto")
    preferred = None if preferred == "auto" else preferred
    available = container_available(preferred)
    image = settings.get("image")

    if engine == "process":
        return ProcessSandbox()
    if engine == "container":
        if not available:
            raise ValueError("sandbox.engine=container 需要 Linux 且存在 podman/docker/nerdctl 容器运行时")
        if not image:
            raise ValueError("sandbox.engine=container 需要配置 sandbox.image")
        return _container_backend(settings, run_id=run_id, mounts=mounts, preferred=preferred)
    if engine == "auto":
        if image and available:
            return _container_backend(settings, run_id=run_id, mounts=mounts, preferred=preferred)
        return ProcessSandbox()
    raise ValueError("sandbox.engine 必须是 auto / process / container")
