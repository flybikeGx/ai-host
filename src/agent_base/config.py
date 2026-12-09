from __future__ import annotations

import os
import re
import shutil
import tomllib
from dataclasses import dataclass, field
from ipaddress import IPv4Address
from pathlib import Path
from urllib.parse import urlparse

from .sso.config import parse_oss, parse_ldap


PROJECT = Path(__file__).resolve().parents[2]

# Route keys already owned by the dsh DeepSeek adapters; registering them on
# the pi-ai adapter would fail plugin load with DUPLICATE_ADAPTER.
RESERVED_PROVIDERS = {"deepseek-official", "deepseek-account"}
PROVIDER_APIS = {"openai-completions", "openai-responses", "anthropic-messages"}
REASONING_LEVELS = {"off", "minimal", "low", "medium", "high", "xhigh", "max"}
PROVIDER_FIELDS = {"adapter", "api", "base_url", "api_key_env", "display_name",
                   "models", "default_context_window", "default_max_tokens", "use_vpn_gateway"}
MODEL_FIELDS = {"id", "name", "context_window", "max_tokens", "input", "reasoning_efforts"}


def _positive_int(value, label: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"{label} 必须是正整数")
    return value


def parse_providers(raw, *, vpn_gateway_ip: str | None = None) -> dict:
    """Validate provider definitions; credentials are env names, never values."""
    if not isinstance(raw, dict):
        raise ValueError("providers 必须是 [providers.<name>] 表")
    result = {}
    for name, definition in raw.items():
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", name):
            raise ValueError(f"provider 名必须是路由标识（小写字母/数字/连字符）：{name!r}")
        if name in RESERVED_PROVIDERS:
            raise ValueError(f"provider 名与内置路由冲突：{name}")
        if not isinstance(definition, dict):
            raise ValueError(f"providers.{name} 必须是表")
        unknown = set(definition) - PROVIDER_FIELDS
        if unknown:
            raise ValueError(f"providers.{name} 包含不支持的字段：{sorted(unknown)}")
        adapter = definition.get("adapter", "pi-ai")
        if adapter != "pi-ai":
            raise ValueError(f"providers.{name}.adapter 目前只支持 pi-ai 适配器")
        api = definition.get("api")
        if api not in PROVIDER_APIS:
            raise ValueError(f"providers.{name}.api 必须是 {sorted(PROVIDER_APIS)} 之一")
        base_url = definition.get("base_url")
        use_vpn_gateway = definition.get("use_vpn_gateway", False)
        if not isinstance(use_vpn_gateway, bool):
            raise ValueError(f"providers.{name}.use_vpn_gateway 必须是布尔值")
        if use_vpn_gateway:
            if not vpn_gateway_ip or "base_url" in definition or api not in {"openai-completions", "openai-responses"}:
                raise ValueError(f"providers.{name}.use_vpn_gateway 需要 runtime.vpn_gateway_ip 和 OpenAI 协议，不能同时配置 base_url")
            base_url = f"http://{vpn_gateway_ip}:32000/v1"
        if not isinstance(base_url, str) or not base_url.startswith(("http://", "https://")):
            raise ValueError(f"providers.{name}.base_url 必须是 HTTP(S) 端点")
        parsed = urlparse(base_url)
        if parsed.username or parsed.query or parsed.fragment or not parsed.netloc:
            raise ValueError(f"providers.{name}.base_url 不得包含凭据、查询或片段")
        api_key_env = definition.get("api_key_env")
        if api_key_env is not None and (not isinstance(api_key_env, str)
                                        or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", api_key_env)):
            raise ValueError(f"providers.{name}.api_key_env 必须是环境变量名（只引用，不写值）")
        display_name = definition.get("display_name")
        if display_name is not None and (not isinstance(display_name, str) or not 1 <= len(display_name) <= 64):
            raise ValueError(f"providers.{name}.display_name 须为 1–64 个字符")
        models = definition.get("models")
        if not isinstance(models, list) or not models:
            raise ValueError(f"providers.{name}.models 必须是非空模型目录")
        cleaned_models = []
        seen = set()
        for entry in models:
            if not isinstance(entry, dict):
                raise ValueError(f"providers.{name}.models 条目必须是表")
            unknown = set(entry) - MODEL_FIELDS
            if unknown:
                raise ValueError(f"providers.{name}.models 条目包含不支持的字段：{sorted(unknown)}")
            model_id = entry.get("id")
            if not isinstance(model_id, str) or not model_id.strip() or model_id in seen:
                raise ValueError(f"providers.{name}.models 需要唯一非空 id")
            seen.add(model_id)
            model = {"id": model_id}
            if entry.get("name") is not None:
                if not isinstance(entry["name"], str) or not entry["name"].strip():
                    raise ValueError(f"providers.{name}.models.{model_id}.name 须为非空文本")
                model["name"] = entry["name"]
            for key in ("context_window", "max_tokens"):
                if entry.get(key) is not None:
                    model[key] = _positive_int(entry[key], f"providers.{name}.models.{model_id}.{key}")
            if entry.get("input") is not None:
                values = entry["input"]
                if not isinstance(values, list) or not values or not all(v in {"text", "image"} for v in values):
                    raise ValueError(f"providers.{name}.models.{model_id}.input 只能是 text/image 数组")
                model["input"] = values
            efforts = entry.get("reasoning_efforts")
            if efforts is not None:
                if efforts is False:
                    model["reasoning_efforts"] = False
                elif isinstance(efforts, dict) and efforts and all(
                        level in REASONING_LEVELS and isinstance(spelling, str) and spelling
                        for level, spelling in efforts.items()):
                    model["reasoning_efforts"] = dict(efforts)
                else:
                    raise ValueError(f"providers.{name}.models.{model_id}.reasoning_efforts 须为 false 或档位映射")
            cleaned_models.append(model)
        provider = {"api": api, "base_url": base_url, "models": cleaned_models}
        for key in ("api_key_env", "display_name", "default_context_window", "default_max_tokens"):
            if definition.get(key) is not None:
                provider[key] = definition[key]
        if provider.get("default_context_window") is not None:
            _positive_int(provider["default_context_window"], f"providers.{name}.default_context_window")
        if provider.get("default_max_tokens") is not None:
            _positive_int(provider["default_max_tokens"], f"providers.{name}.default_max_tokens")
        result[name] = provider
    return result


@dataclass
class Config:
    path: Path
    data: Path
    runtime: dict = field(default_factory=dict)
    max_concurrent: int = 2
    guardian: dict = field(default_factory=dict)
    oss: dict = field(default_factory=dict)
    ldap: dict = field(default_factory=dict)
    web: dict = field(default_factory=dict)
    per_user_max_turns: int = 8
    per_user_max_streams: int = 4
    file_hub: dict = field(default_factory=lambda: {"enabled": True})
    # MCP 域命名空间：enforce = 包 ID 列表或 "all"；未列出的包为 shadow（只记录不拒绝）。
    namespaces: dict = field(default_factory=lambda: {"enforce": []})
    sandbox: dict = field(default_factory=dict)
    # 允许服务注册引用的环境变量名白名单；空集合 = 不允许任何服务凭据。
    service_credentials: frozenset[str] = field(default_factory=frozenset)

    def web_auth_mode(self) -> str:
        mode = os.environ.get("AGENT_BASE_WEB_AUTH", self.web.get("auth", "hybrid"))
        if not isinstance(mode, str) or mode not in {"hybrid", "jwt"}:
            raise ValueError("web.auth 必须是 hybrid / jwt")
        return mode

    @classmethod
    def load(cls, filename: str | Path | None = None) -> "Config":
        filename = filename or os.environ.get("AGENT_BASE_CONFIG") or PROJECT / "agent-base.toml"
        path = Path(filename).expanduser().resolve()
        if not path.is_file():
            raise ValueError(f"配置不存在：{path}。先运行 agent-base init。")
        with path.open("rb") as stream:
            raw = tomllib.load(stream)
        runtime = raw.get("runtime", {})
        if runtime.get("engine", "dsh") not in {"dsh", "codeagent"}:
            raise ValueError("runtime.engine 只支持 dsh / codeagent")
        command = runtime.get("command", [])
        if not isinstance(command, list) or not command or not all(isinstance(x, str) and x for x in command):
            raise ValueError("runtime.command 必须是非空 argv 数组")
        if "vpn_gateway_ip" in runtime:
            ip = runtime["vpn_gateway_ip"]
            try:
                if not isinstance(ip, str):
                    raise ValueError
                runtime["vpn_gateway_ip"] = str(IPv4Address(ip))
            except ValueError:
                raise ValueError("runtime.vpn_gateway_ip 必须是 IPv4 地址，不含端口") from None
        providers = parse_providers(raw.get("providers", {}), vpn_gateway_ip=runtime.get("vpn_gateway_ip"))
        runtime["providers"] = providers
        validate_selection(runtime)
        root = Path(raw.get("storage", {}).get("root", ".agent-base")).expanduser()
        data = (root if root.is_absolute() else path.parent / root).resolve()
        cap = raw.get("queue", {}).get("max_concurrent", 2)
        if not isinstance(cap, int) or not 1 <= cap <= 32:
            raise ValueError("max_concurrent 必须是 1–32 的整数")
        timeout = runtime.get("timeout_seconds", 1800)
        if not isinstance(timeout, (int, float)) or not 1 <= timeout <= 86400:
            raise ValueError("timeout_seconds 必须在 1–86400 之间")
        guardian = _parse_guardian(raw.get("guardian", {}))
        oss = parse_oss(raw.get("oss", {}))
        ldap = parse_ldap(raw.get("ldap", {}))
        web = raw.get("web", {})
        if not isinstance(web, dict):
            raise ValueError("web 必须是表")
        allowed_hosts = web.get("allowed_hosts", ["localhost", "127.0.0.1", "[::1]", "testserver"])
        if not isinstance(allowed_hosts, list) or not allowed_hosts or \
                not all(isinstance(h, str) and h for h in allowed_hosts):
            raise ValueError("web.allowed_hosts 必须是非空字符串列表")
        web["allowed_hosts"] = allowed_hosts
        host = web.get("host", "127.0.0.1")
        if not isinstance(host, str) or not host:
            raise ValueError("web.host 必须是非空字符串")
        web["host"] = host
        forwarded_allow_ips = web.get("forwarded_allow_ips", "127.0.0.1")
        if not isinstance(forwarded_allow_ips, str) or not forwarded_allow_ips:
            raise ValueError("web.forwarded_allow_ips 必须是非空字符串")
        web["forwarded_allow_ips"] = forwarded_allow_ips
        file_hub = _parse_file_hub(raw.get("file_hub", {}))
        sandbox = _parse_sandbox(raw.get("sandbox", {}))
        service_credentials = _parse_services(raw.get("services", {}))
        result = cls(path, data, runtime, cap, guardian, oss=oss, ldap=ldap, web=web,
                     file_hub=file_hub, sandbox=sandbox, service_credentials=service_credentials,
                     namespaces=_parse_namespaces(raw.get("namespaces", {})))
        result.web_auth_mode()
        result.per_user_max_turns = _web_limit(
            os.environ.get("AGENT_BASE_WEB_PER_USER_TURNS", web.get("per_user_max_turns", 8)),
            "web.per_user_max_turns")
        result.per_user_max_streams = _web_limit(
            os.environ.get("AGENT_BASE_WEB_PER_USER_STREAMS", web.get("per_user_max_streams", 4)),
            "web.per_user_max_streams")
        return result


def _parse_namespaces(raw) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("namespaces 必须是表")
    unknown = set(raw) - {"enforce"}
    if unknown:
        raise ValueError(f"namespaces 包含不支持的字段：{sorted(unknown)}")
    enforce = raw.get("enforce", [])
    if enforce != "all" and not (isinstance(enforce, list)
                                 and all(isinstance(item, str) and item for item in enforce)):
        raise ValueError('namespaces.enforce 必须是包 ID 列表或 "all"')
    return {"enforce": enforce}


def _web_limit(value, label: str) -> int:
    """§9/§12: per-user limits are integers in 1–32; zero never means unlimited."""
    if isinstance(value, str):
        try:
            value = int(value.strip())
        except ValueError:
            raise ValueError(f"{label} 必须是 1–32 的整数") from None
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 32:
        raise ValueError(f"{label} 必须是 1–32 的整数")
    return value


def _parse_file_hub(raw) -> dict:
    """Shared File Hub settings; enabled by default and never per-Agent scoped."""
    if not isinstance(raw, dict):
        raise ValueError("file_hub 必须是表")
    unknown = set(raw) - {"enabled", "public_url", "upload_ttl_seconds"}
    if unknown:
        raise ValueError(f"file_hub 包含不支持的字段：{sorted(unknown)}")
    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ValueError("file_hub.enabled 必须是布尔值")
    result = {"enabled": enabled}
    public = raw.get("public_url")
    if public is not None:
        if not isinstance(public, str) or not public.startswith(("http://", "https://")):
            raise ValueError("file_hub.public_url 必须是 HTTP(S) 端点")
        parsed = urlparse(public)
        if parsed.username or parsed.password or parsed.query or parsed.fragment or not parsed.netloc:
            raise ValueError("file_hub.public_url 不得包含凭据、查询或片段")
        result["public_url"] = public.rstrip("/")
    ttl = raw.get("upload_ttl_seconds", 7 * 24 * 60 * 60)
    if not isinstance(ttl, int) or isinstance(ttl, bool) or not 60 <= ttl <= 90 * 24 * 60 * 60:
        raise ValueError("file_hub.upload_ttl_seconds 必须在 60–7776000 之间")
    result["upload_ttl_seconds"] = ttl
    return result


def _parse_guardian(raw) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("guardian 必须是表")
    unknown = set(raw) - {"enabled", "interval_seconds", "model", "effort", "timeout_seconds"}
    if unknown:
        raise ValueError(f"guardian 包含不支持的字段：{sorted(unknown)}")
    result = {"enabled": bool(raw.get("enabled", False)), "interval_seconds": raw.get("interval_seconds", 300)}
    if not isinstance(result["interval_seconds"], (int, float)) or not 30 <= result["interval_seconds"] <= 86400:
        raise ValueError("guardian.interval_seconds 必须在 30–86400 之间")
    for key in ("model", "effort"):
        if raw.get(key) is not None:
            if not isinstance(raw[key], str) or not raw[key].strip():
                raise ValueError(f"guardian.{key} 必须是非空文本")
            result[key] = raw[key]
    if raw.get("timeout_seconds") is not None:
        if not isinstance(raw["timeout_seconds"], (int, float)) or not 60 <= raw["timeout_seconds"] <= 86400:
            raise ValueError("guardian.timeout_seconds 必须在 60–86400 之间")
        result["timeout_seconds"] = raw["timeout_seconds"]
    return result


def _parse_services(raw) -> frozenset[str]:
    """服务注册可引用的环境变量白名单；默认空，避免随手引用进程里的任意密钥。"""
    if not isinstance(raw, dict):
        raise ValueError("services 必须是表")
    unknown = set(raw) - {"credential_env"}
    if unknown:
        raise ValueError(f"services 包含不支持的字段：{sorted(unknown)}")
    values = raw.get("credential_env", [])
    if not isinstance(values, list) or not all(isinstance(item, str) for item in values):
        raise ValueError("services.credential_env 必须是字符串数组")
    extra = os.environ.get("AGENT_BASE_SERVICE_CREDENTIALS", "")
    values = list(values) + [item.strip() for item in extra.split(",") if item.strip()]
    for name in values:
        if not re.fullmatch(r"[A-Z_a-z][A-Z_a-z0-9]*", name):
            raise ValueError(f"services.credential_env 非法环境变量名：{name!r}")
    return frozenset(values)


def _parse_sandbox(raw) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("sandbox 必须是表")
    if not raw:
        return {}
    unknown = set(raw) - {"engine", "runtime", "image", "user", "network", "internal_network",
                          "memory", "cpus", "pids_limit", "tmpfs_size", "isolate_engine"}
    if unknown:
        raise ValueError(f"sandbox 包含不支持的字段：{sorted(unknown)}")
    engine = raw.get("engine", "auto")
    if engine not in {"auto", "process", "container"}:
        raise ValueError("sandbox.engine 必须是 auto / process / container")
    runtime = raw.get("runtime", "auto")
    if runtime not in {"auto", "podman", "docker", "nerdctl"}:
        raise ValueError("sandbox.runtime 必须是 auto / podman / docker / nerdctl")
    result = {"engine": engine, "runtime": runtime}
    image = raw.get("image")
    if image is not None:
        if not isinstance(image, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,255}", image):
            raise ValueError("sandbox.image 必须是有效镜像名（不含空白或运行参数）")
        result["image"] = image
    user = raw.get("user", "1000:1000")
    if not isinstance(user, str) or not re.fullmatch(
            r"^(?:[0-9]+|[a-zA-Z_][a-zA-Z0-9_-]*)(?::(?:[0-9]+|[a-zA-Z_][a-zA-Z0-9_-]*))?$", user):
        raise ValueError("sandbox.user 必须形如 uid 或 uid:gid")
    if user in {"0", "0:0", "root", "root:root", "root:0", "0:root"}:
        raise ValueError("sandbox.user 必须是非 root 用户")
    result["user"] = user
    network = raw.get("network", "none")
    if network not in {"none", "internal", "host"}:
        raise ValueError("sandbox.network 必须是 none / internal / host")
    result["network"] = network
    internal = raw.get("internal_network")
    if internal is not None:
        if not isinstance(internal, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", internal):
            raise ValueError("sandbox.internal_network 必须是有效的网络名")
        result["internal_network"] = internal
    if network == "internal" and not internal:
        raise ValueError("sandbox.network=internal 需要配置 sandbox.internal_network")
    for key, default in (("memory", "512m"), ("tmpfs_size", "64m")):
        value = raw.get(key, default)
        if not isinstance(value, str) or not re.fullmatch(r"^[0-9]+(?:[bkmg]i?b?)?$", value, re.IGNORECASE):
            raise ValueError(f"sandbox.{key} 必须是容量字符串（如 512m）")
        result[key] = value
    cpus = raw.get("cpus", "1.0")
    if isinstance(cpus, bool):
        raise ValueError("sandbox.cpus 必须是数字或字符串")
    try:
        cpus_float = float(cpus)
    except (TypeError, ValueError):
        raise ValueError("sandbox.cpus 必须是数字或字符串") from None
    if not 0 < cpus_float <= 64:
        raise ValueError("sandbox.cpus 必须在 (0,64] 之间")
    result["cpus"] = str(cpus)
    pids = raw.get("pids_limit", 256)
    if not isinstance(pids, int) or isinstance(pids, bool) or not 1 <= pids <= 4096:
        raise ValueError("sandbox.pids_limit 必须是 1–4096 的整数")
    result["pids_limit"] = pids
    isolate = raw.get("isolate_engine", False)
    if not isinstance(isolate, bool):
        raise ValueError("sandbox.isolate_engine 必须是布尔值")
    result["isolate_engine"] = isolate
    return result


def validate_selection(runtime: dict):
    model = runtime.get("model")
    if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,127}", model):
        raise ValueError("model 必须是有效模型 ID，不得包含空格或 shell 字符")
    effort = runtime.get("effort")
    if effort is not None and (not isinstance(effort, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", effort)):
        raise ValueError("effort 必须是有效档位名")
    if runtime.get("engine") == "codeagent" and effort not in {"low", "medium", "high", "max"}:
        raise ValueError("CodeAgent effort 只支持 low/medium/high/max")
    validate_provider_selection(runtime)


def validate_provider_selection(runtime: dict):
    """Custom providers fail closed: no fallback route, model, or effort."""
    provider = runtime.get("provider", "deepseek-official")
    providers = runtime.get("providers") or {}
    if provider in RESERVED_PROVIDERS:
        # Built-in DeepSeek routes; the CLI passes model ids through unchanged and
        # resolves (or reports) its own credential.
        return
    if provider not in providers:
        raise ValueError(f"未定义 provider：{provider}。在 [providers.{provider}] 定义或改用 deepseek-official，不会自动回退")
    entry = next((m for m in providers[provider]["models"] if m["id"] == runtime.get("model")), None)
    if entry is None:
        raise ValueError(f"模型 {runtime.get('model')} 不在 provider {provider} 的模型目录中")
    effort = runtime.get("effort")
    if effort is not None:
        efforts = entry.get("reasoning_efforts")
        if efforts is False or not isinstance(efforts, dict) or effort not in efforts:
            raise ValueError(f"模型 {runtime.get('model')} 未声明推理档位 {effort}（providers.{provider} 模型目录）")


def initialize(path: Path, *, engine: str = "dsh", command: str | None = None) -> Path:
    import json

    path = path.expanduser().resolve()
    if path.exists():
        raise ValueError(f"保留现有配置：{path}")
    local = PROJECT / ".runtime" / "dsh" / "node_modules" / ".bin" / ("dsh.cmd" if os.name == "nt" else "dsh")
    executable = command or (str(local) if engine == "dsh" and local.exists() else shutil.which(engine) or engine)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '[storage]\nroot = ".agent-base"\n\n[queue]\nmax_concurrent = 2\n\n'
        '# 共享文件中转站（默认启用；public_url 供反向代理时填写外部地址）\n'
        '[file_hub]\nenabled = true\n# public_url = "https://agent-base.example.com"\n'
        '# upload_ttl_seconds = 604800\n\n[runtime]\n'
        f'engine = {json.dumps(engine)}\ncommand = {json.dumps([executable])}\n'
        'provider = "deepseek-official"\nmodel = "deepseek-flash"\neffort = "high"\n'
        'timeout_seconds = 1800\npermission_mode = "workspace-write"\n'
        'approval_policy = "never"\n\n'
        '# 内部网关示例（凭据只引用环境变量名，不写入本文件）：\n'
        '# [providers.internal-gateway]\n'
        '# api = "openai-completions"\n'
        '# base_url = "https://llm.internal.example/v1"\n'
        '# api_key_env = "INTERNAL_GATEWAY_API_KEY"\n'
        '# [[providers.internal-gateway.models]]\n'
        '# id = "internal-flash"\n'
        '# context_window = 131072\n'
        '# [providers.internal-gateway.models.reasoning_efforts]\n'
        '# high = "high"\n'
        '# 切换：runtime.provider = "internal-gateway"，model 填目录内 id。\n\n'
        '# CodeAgent: 设置 engine/command/model，并按内网实际版本调整 capabilities。\n'
        '# config_dir = "C:/Users/me/.cac"\n'
        '# max_concurrent 建议先改为 1，验证共享账号并发后再增加。\n'
        '\n'
        '# 企业内网（OSS）统一登录（可选）：OSS 代理 + client_code 轮询。\n'
        '# 只配 endpoint 即可启用；其余回跳/token/身份路径由它派生。\n'
        '# [oss]\n'
        '# endpoint = "https://codeagentcli.rnd.huawei.com/codeAgentPro"  # CodeAgent CLI 代理基址（callback/getToken/getUserDetail）\n'
        '# authorize_url = "https://ssoproxysvr.cd-cloud-ssoproxysvr.szv.dragon.tools.huawei.com/ssoproxysvr/oauth2/authorize"  # 可选，默认即此内网 SSO 授权页\n'
        '# client_id = "com.huawei.devmind.codebot.apibot"\n'
        '# scope = "1000"\n'
        '# scope_resource = "devuc"\n'
        '\n'
        '# 企业 AD 目录（LDAP，可选）：OSS 登录后查部门/姓名（匿名、明文）。\n'
        '# 只配 host 即可启用；域账号=首字母+8位数字，工号=8位数字（不足左补0）；\n'
        '# 部门属性用 physicalDeliveryOfficeName。\n'
        '# [ldap]\n'
        '# backend = "auto"  # auto | ado | ldap | mock；auto 按环境自动选\n'
        '# host = "china.huawei.com"\n'
        '# base_dn = "DC=china,DC=huawei,DC=com"\n'
        '# port = 389\n'
        '# use_ssl = false\n'
        '\n'
        '# 服务注册凭据白名单（可选）：只有列出的环境变量可被 credential_ref 引用；默认不允许。\n'
        '# [services]\n'
        '# credential_env = ["SERVICE_TOKEN"]\n'
        '\n'
        '# Web 服务（可选）：\n'
        '# [web]\n'
        '# allowed_hosts = ["localhost", "127.0.0.1", "[::1]", "testserver", "agentbase.internal.example.com"]\n'
        '# host = "127.0.0.1"  # 或 serve --host 0.0.0.0\n'
        '# forwarded_allow_ips = "127.0.0.1"  # 信任哪些反代 IP 的 X-Forwarded-*（HTTPS 反代时改这里）\n'
        '\n'
        '# 执行隔离（默认关闭，回退到进程组隔离）：\n'
        '# [sandbox]\n'
        '# engine = "auto"      # auto | process | container；auto 在配置 image 且检测到容器运行时后启用容器\n'
        '# runtime = "auto"     # auto | podman | docker | nerdctl\n'
        '# image = "agent-base-sandbox:latest"  # 镜像需含 git/uv/python 与任务所需运行环境\n'
        '# user = "1000:1000"   # 容器内非 root 身份\n'
        '# network = "none"     # none（默认断网）| internal（内网，需 internal_network）| host\n'
        '# internal_network = "agent-base-intranet"\n'
        '# memory = "512m"\n'
        '# cpus = "1.0"\n'
        '# pids_limit = 256\n'
        '# tmpfs_size = "64m"\n'
        '# isolate_engine = false  # true 时把整个引擎也放进容器（完整 job 隔离，需镜像含 agent 运行时）\n', encoding="utf-8")
    return path
