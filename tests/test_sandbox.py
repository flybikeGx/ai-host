"""Sandbox selection, container argv contract and process fallback behaviour."""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_base import sandbox as sb
from agent_base.config import Config
from agent_base.processes import Cancelled, DeadlineExceeded


def _config_file(tmp_path, fragment: str) -> Config:
    file = tmp_path / "config.toml"
    file.write_text('[storage]\nroot="data"\n[queue]\nmax_concurrent=2\n'
                    '[runtime]\nengine="dsh"\ncommand=["dsh"]\nmodel="m"\n' + fragment, encoding="utf-8")
    return Config.load(file)


def _namespace(settings: dict) -> SimpleNamespace:
    return SimpleNamespace(sandbox=settings)


def _stub_runtime(tmp_path, name="podman") -> tuple[Path, Path]:
    """A fake container runtime that appends each invocation's argv to a file."""
    out = tmp_path / f"{name}-argv.txt"
    script = tmp_path / name
    script.write_text(
        "#!/bin/sh\n"
        "{ for a in \"$@\"; do printf '%s\\n' \"$a\"; done; printf '%s\\n' '---'; } >> "
        + repr(str(out)) + "\n")
    script.chmod(0o755)
    return script, out


def _blocks(out: Path) -> list[list[str]]:
    blocks, current = [], []
    for line in out.read_text().splitlines():
        if line == "---":
            blocks.append(current)
            current = []
        else:
            current.append(line)
    return blocks


# --- config parsing ---

def test_sandbox_defaults_to_process(config):
    assert config.sandbox == {}
    assert isinstance(sb.build_sandbox(config), sb.ProcessSandbox)


def test_sandbox_config_full(tmp_path):
    config = _config_file(tmp_path, '\n[sandbox]\nengine="container"\nruntime="podman"\nimage="sandbox:latest"\n'
                                    'user="1001:1001"\nnetwork="internal"\ninternal_network="intranet"\n'
                                    'memory="1g"\ncpus=2\npids_limit=512\ntmpfs_size="128m"\nisolate_engine=true\n')
    assert config.sandbox["engine"] == "container"
    assert config.sandbox["runtime"] == "podman"
    assert config.sandbox["user"] == "1001:1001"
    assert config.sandbox["network"] == "internal"
    assert config.sandbox["internal_network"] == "intranet"
    assert config.sandbox["memory"] == "1g"
    assert config.sandbox["cpus"] == "2"
    assert config.sandbox["pids_limit"] == 512
    assert config.sandbox["isolate_engine"] is True


@pytest.mark.parametrize("fragment,message", [
    ('engine="bogus"', "sandbox.engine"),
    ('user="0:0"', "非 root"),
    ('network="internal"', "internal_network"),
    ('memory="lots"', "sandbox.memory"),
    ('pids_limit=0', "pids_limit"),
    ('isolate_engine="yes"', "isolate_engine"),
    ('image="bad image"', "sandbox.image"),
    ('cpus=-1', "sandbox.cpus"),
    ('unknown_field=1', "不支持的字段"),
])
def test_sandbox_config_rejects_invalid(tmp_path, fragment, message):
    with pytest.raises(ValueError, match=message):
        _config_file(tmp_path, "\n[sandbox]\n" + fragment + "\n")


# --- runtime detection ---

def test_find_runtime_prefers_and_falls_back(tmp_path, monkeypatch):
    docker, _ = _stub_runtime(tmp_path, "docker")
    podman, _ = _stub_runtime(tmp_path, "podman")
    monkeypatch.setenv("PATH", str(tmp_path))
    assert sb.find_runtime("docker") == str(docker)
    assert sb.find_runtime("nerdctl") == str(podman)  # nerdctl absent → falls back
    assert sb.find_runtime(None) == str(podman)  # podman is first in the fallback order


def test_container_available_requires_linux_and_runtime(tmp_path, monkeypatch):
    _stub_runtime(tmp_path, "podman")
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(sys, "platform", "darwin")
    assert sb.container_available() is False
    monkeypatch.setattr(sys, "platform", "linux")
    assert sb.container_available() is True


# --- backend selection ---

def test_build_sandbox_selection(monkeypatch):
    assert isinstance(sb.build_sandbox(_namespace({})), sb.ProcessSandbox)
    assert isinstance(sb.build_sandbox(_namespace({"engine": "process"})), sb.ProcessSandbox)
    assert isinstance(sb.build_sandbox(_namespace({"engine": "auto", "image": "img"})), sb.ProcessSandbox)
    with pytest.raises(ValueError):
        sb.build_sandbox(_namespace({"engine": "container"}))
    with pytest.raises(ValueError):
        sb.build_sandbox(_namespace({"engine": "container", "image": "img"}))
    with pytest.raises(ValueError):
        sb.build_sandbox(_namespace({"engine": "bogus"}))


def test_build_sandbox_auto_prefers_container(monkeypatch, tmp_path):
    monkeypatch.setattr(sb, "container_available", lambda preferred=None: True)
    monkeypatch.setattr(sb, "find_runtime", lambda preferred=None: "/usr/bin/podman")
    sandbox = sb.build_sandbox(_namespace({"engine": "auto", "image": "img"}), run_id="r1", mounts=[Path("/job")])
    assert isinstance(sandbox, sb.ContainerSandbox)
    assert sandbox.image == "img"
    assert sandbox.user == "1000:1000"
    assert "/job" in sandbox.mounts


def test_build_sandbox_resolves_and_dedupes_mounts(monkeypatch, tmp_path):
    monkeypatch.setattr(sb, "container_available", lambda preferred=None: True)
    monkeypatch.setattr(sb, "find_runtime", lambda preferred=None: "/usr/bin/podman")
    job = tmp_path / "job"
    duplicate = tmp_path / ".." / tmp_path.name / "job"
    sandbox = sb.build_sandbox(_namespace({"engine": "auto", "image": "img"}), mounts=[job, job, duplicate])
    assert list(sandbox.mounts) == [str(job.resolve())]


def test_validate_mounts_requires_absolute_container_path():
    with pytest.raises(ValueError):
        sb._validate_mounts({"/host": "relative"})


# --- container argv contract ---

def test_container_sandbox_builds_runtime_argv(tmp_path):
    stub, out = _stub_runtime(tmp_path, "podman")
    job = tmp_path / "job"
    job.mkdir()
    cwd = tmp_path / "work"
    cwd.mkdir()
    sandbox = sb.ContainerSandbox(str(stub), image="sandbox:latest", user="1001:1001",
                                  network="none", memory="1g", cpus="2", pids_limit=128,
                                  tmpfs_size="128m", mounts={str(job): "/mnt/job"}, run_id="job123")
    code = sandbox.run(["echo", "hi"], cwd=cwd, env={"A": "B", "SECRET": "x"},
                       output=tmp_path / "out.log", error=tmp_path / "err.log",
                       deadline=time.time() + 30, cancelled=lambda: False)
    assert code == 0
    blocks = _blocks(out)
    assert blocks and blocks[-1][:2] == ["rm", "-f"]  # cleanup invocation
    args = blocks[0]
    assert args[0] == "run"
    assert args[args.index("--user") + 1] == "1001:1001"
    assert "--read-only" in args
    assert args[args.index("--network") + 1] == "none"
    assert args[args.index("--memory") + 1] == "1g"
    assert args[args.index("--memory-swap") + 1] == "1g"
    assert args[args.index("--cpus") + 1] == "2"
    assert args[args.index("--pids-limit") + 1] == "128"
    assert args[args.index("--tmpfs") + 1] == "/tmp:rw,size=128m"
    assert args[args.index("--workdir") + 1] == str(cwd)
    assert args[args.index("--volume") + 1] == f"{job}:/mnt/job:rw"
    assert "--env-file" in args
    env_file = args[args.index("--env-file") + 1]
    assert not Path(env_file).exists()  # cleaned up after the run
    assert args[-3:] == ["sandbox:latest", "echo", "hi"]


def test_container_network_flag_and_name():
    assert sb.ContainerSandbox("/bin/false", image="img")._network_flag() == "none"
    assert sb.ContainerSandbox("/bin/false", image="img", network="host")._network_flag() == "host"
    assert sb.ContainerSandbox("/bin/false", image="img", network="internal",
                               internal_network="intranet")._network_flag() == "intranet"
    assert sb.ContainerSandbox("/bin/false", image="img", network="internal")._network_flag() == "internal"
    name = sb.ContainerSandbox("/bin/false", image="img")._name("my label!")
    assert name.startswith("agent-base-my-label-")


def test_env_file_written_readable_only_by_owner():
    sandbox = sb.ContainerSandbox("/bin/false", image="img")
    file = sandbox._env_file({"A": "B"})
    try:
        assert file.read_text() == "A=B\n"
        assert file.stat().st_mode & 0o777 == 0o600
    finally:
        file.unlink(missing_ok=True)
    assert sandbox._env_file({}) is None


# --- process fallback behaviour ---

def test_process_sandbox_runs_and_captures(tmp_path):
    sandbox = sb.ProcessSandbox()
    code = sandbox.run([sys.executable, "-c", "print('ok')"], cwd=tmp_path, env=dict(os.environ),
                       output=tmp_path / "o.log", error=tmp_path / "e.log",
                       deadline=time.time() + 30, cancelled=lambda: False)
    assert code == 0
    assert "ok" in (tmp_path / "o.log").read_text()


def test_process_sandbox_deadline_and_cancel(tmp_path):
    sandbox = sb.ProcessSandbox()
    with pytest.raises(DeadlineExceeded):
        sandbox.run([sys.executable, "-c", "import time;time.sleep(5)"], cwd=tmp_path, env=dict(os.environ),
                    output=tmp_path / "o.log", error=tmp_path / "e.log", deadline=time.time() - 1,
                    cancelled=lambda: False)
    with pytest.raises(Cancelled):
        sandbox.run([sys.executable, "-c", "print(1)"], cwd=tmp_path, env=dict(os.environ),
                    output=tmp_path / "o2.log", error=tmp_path / "e2.log", deadline=time.time() + 30,
                    cancelled=lambda: True)
