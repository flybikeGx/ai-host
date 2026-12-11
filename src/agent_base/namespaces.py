"""Per-domain MCP namespaces: registry, caller views, signed view grants.

See docs/McpNamespaceDesign.md. Every MCP package that declares
``namespaces.mode: per-domain`` partitions its data by governance domain: the
namespace id *is* the domain id, plus one ``platform`` namespace readable by
every member. Only this module decides which namespaces a caller can see
(``view_for``); MCP servers receive that decision, they never derive it.

Third-party packages consume the decision through public contracts only:

* a signed v2 view grant (Ed25519 compact JWS) they verify with the platform
  public key, never with a shared secret;
* the namespace registry (pull, with an ETag revision) and an optional
  desired-state push to the package's declared ``namespaces.sync.path``;
* grant introspection, so writes can check that the caller is still live.

First-party Knowledge and File Hub keep their own opaque, liveness-checked
grants; the platform stores the same computed view inside those grants.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import secrets
import time
from dataclasses import dataclass, field, replace
from pathlib import Path

PLATFORM = "platform"
RIGHTS = ("read", "write", "manage")
RANK = {right: index for index, right in enumerate(RIGHTS)}
MODES = ("none", "per-domain")
ENFORCEMENT = ("shadow", "enforce")
GRANT_TYPE = "agent-base-ns+jwt"
MAX_GRANT_SECONDS = 24 * 3600

# Package-specific governance permissions that lift a member's read right in a
# domain. Read itself comes from domain membership (design decision 1).
DEFAULT_PERMISSION_RIGHTS = {"write": (), "manage": ()}


class NamespaceError(Exception):
    def __init__(self, message: str, status: int = 403, code: str = "namespace_forbidden"):
        super().__init__(message)
        self.status = status
        self.code = code


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def expand_rights(rights) -> list[str]:
    """Rights are cumulative: write implies read, manage implies both."""
    top = max((RANK[right] for right in rights if right in RANK), default=-1)
    return list(RIGHTS[:top + 1])


def _merge(view: dict, namespace: str, rights) -> None:
    current = view.get(namespace, [])
    merged = expand_rights([*current, *rights])
    if merged:
        view[namespace] = merged


def platform_url_file(config) -> Path:
    return state_dir(config) / "platform-endpoint.json"


def record_platform_url(config, port: int) -> None:
    """Written by ``agent-base serve`` so package processes can reach the API."""
    file = platform_url_file(config)
    temporary = file.with_suffix(".tmp-" + secrets.token_hex(4))
    from .processes import identity
    temporary.write_text(json.dumps({"url": f"http://127.0.0.1:{int(port)}", "pid": os.getpid(),
                                     "birth": identity(os.getpid())}), encoding="utf-8")
    temporary.replace(file)


def platform_url(config) -> str | None:
    try:
        value = json.loads(platform_url_file(config).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    from .processes import alive
    return value.get("url") if alive(value.get("pid"), value.get("birth")) else None


def launch_environment(config, package_id: str) -> dict:
    """Extra environment for a per-domain package process (see the SDK)."""
    env = {"AGENT_BASE_NAMESPACE_PUBLIC_KEY": str(public_key_file(config)),
           "AGENT_BASE_NAMESPACE_MODE": enforcement(config, package_id)}
    url = platform_url(config)
    if url:
        env["AGENT_BASE_PLATFORM_URL"] = url
    return env


def state_dir(config) -> Path:
    path = Path(config.data) / "namespaces"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def control_store(config):
    from .governance.store import ControlStore
    return ControlStore(Path(config.data))


def default_domain_id(store) -> str | None:
    from .chat_migration import default_domain
    with store.connection() as conn:
        row = default_domain(conn)
    return row[0] if row else None


# --------------------------------------------------------------------------- #
# Package policy (from mcp.yaml ``namespaces``)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Policy:
    mode: str = "none"
    platform_namespace: bool = True
    tool_rights: dict = field(default_factory=dict)
    permission_rights: dict = field(default_factory=lambda: dict(DEFAULT_PERMISSION_RIGHTS))
    sync_path: str | None = None
    # Names of the package's declared custom permissions (McpPackage.custom_permissions).
    custom: tuple = ()

    @property
    def per_domain(self) -> bool:
        return self.mode == "per-domain"


def _custom_permission_rights(base: dict, custom) -> dict:
    """Fold declared custom permissions into a ``permission_rights`` mapping."""
    rights = {right: tuple(base.get(right, ())) for right in ("write", "manage")}
    for item in custom:
        right = item.get("grants")
        if right in rights and item["name"] not in rights[right]:
            rights[right] = (*rights[right], item["name"])
    return rights


def parse_policy(raw, custom=()) -> Policy:
    """Validate the ``namespaces`` manifest section; absent means mode none.

    ``custom`` is the package's ``custom_permissions`` list (dicts with at least
    ``name`` and ``grants``). A declared name may be used as a ``tool_rights``
    value and, when it grants ``write``/``manage``, it also lifts that right
    inside a domain.
    """
    custom = list(custom or ())
    declared_names = tuple(item["name"] for item in custom)
    if raw is None:
        if not custom:
            return Policy()
        return Policy(custom=declared_names,
                      permission_rights=_custom_permission_rights(DEFAULT_PERMISSION_RIGHTS, custom))
    if not isinstance(raw, dict):
        raise ValueError("namespaces 必须是映射")
    unknown = set(raw) - {"mode", "platform_namespace", "tool_rights", "permission_rights", "sync"}
    if unknown:
        raise ValueError(f"namespaces 含未知字段：{sorted(unknown)}")
    mode = raw.get("mode", "none")
    if mode not in MODES:
        raise ValueError("namespaces.mode 必须是 none 或 per-domain")
    platform = raw.get("platform_namespace", True)
    if not isinstance(platform, bool):
        raise ValueError("namespaces.platform_namespace 必须是布尔值")
    allowed = set(RIGHTS) | set(declared_names)
    tool_rights = raw.get("tool_rights", {}) or {}
    if not isinstance(tool_rights, dict) or not all(
            isinstance(name, str) and value in allowed for name, value in tool_rights.items()):
        raise ValueError("namespaces.tool_rights 必须是 工具名 → read/write/manage 或已声明的自定义权限名")
    permission_rights = dict(DEFAULT_PERMISSION_RIGHTS)
    for right, names in (raw.get("permission_rights", {}) or {}).items():
        if right not in ("write", "manage") or not isinstance(names, list) or not all(
                isinstance(name, str) and name for name in names):
            raise ValueError("namespaces.permission_rights 只能声明 write/manage 的治理权限名列表")
        permission_rights[right] = tuple(names)
    permission_rights = _custom_permission_rights(permission_rights, custom)
    sync = raw.get("sync")
    sync_path = None
    if sync is not None:
        if not isinstance(sync, dict) or set(sync) != {"path"} or not isinstance(sync["path"], str) \
                or not sync["path"].startswith("/"):
            raise ValueError("namespaces.sync 只能包含以 / 开头的 path")
        sync_path = sync["path"]
    return Policy(mode, platform, dict(tool_rights), permission_rights, sync_path, declared_names)


# Builtin adapters that predate manifests still need a policy.
BUILTIN_POLICIES = {
    "file-hub": Policy("per-domain", True, {}, {"write": ("file.write",), "manage": ("file.delete", "quota.manage")}),
    "knowledge": Policy("per-domain", True, {}, {"write": ("knowledge.write",), "manage": ("knowledge.admin",)}),
}


def policy_for(config, package_id: str) -> Policy:
    try:
        from .mcp_packages import default_registry
        package = default_registry(config.data).packages.get(package_id)
    except Exception:
        package = None
    custom = list(getattr(package, "custom_permissions", None) or ()) if package is not None else []
    if package is not None and package.manifest.get("namespaces") is not None:
        return parse_policy(package.manifest.get("namespaces"), custom)
    base = BUILTIN_POLICIES.get(package_id, Policy())
    if not custom:
        return base
    # Builtin adapters keep their per-domain policy; custom permissions only add.
    return replace(base, custom=tuple(item["name"] for item in custom),
                   permission_rights=_custom_permission_rights(base.permission_rights, custom))


def enforcement(config, package_id: str) -> str:
    """Operator-owned switch (config ``[namespaces] enforce``); shadow by default."""
    settings = getattr(config, "namespaces", None) or {}
    enforced = settings.get("enforce", [])
    if enforced == "all" or (isinstance(enforced, list) and package_id in enforced):
        return "enforce"
    return "shadow"


# --------------------------------------------------------------------------- #
# Registry
# --------------------------------------------------------------------------- #
def registry(store, *, platform_namespace: bool = True) -> dict:
    """Desired namespaces with a content revision usable as an ETag."""
    items = []
    for domain in sorted(store.list_domains(), key=lambda d: (d["created"], d["id"])):
        items.append({"id": domain["id"], "domain_id": domain["id"], "code": domain["code"],
                      "name": domain["name"],
                      "state": "active" if domain.get("status", "active") == "active" else "readonly"})
    if platform_namespace:
        items.append({"id": PLATFORM, "domain_id": None, "code": PLATFORM, "name": "平台公共",
                      "state": "active"})
    revision = hashlib.sha256(_canonical(items)).hexdigest()[:16]
    return {"revision": revision, "namespaces": items}


# --------------------------------------------------------------------------- #
# Views
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Principal:
    """Who is calling. ``kind`` is user or agent.

    Agents: ``agent`` is repo, default or admin; ``domain_id`` is the home
    domain (installation domain, or the conversation domain for the Default
    Agent); ``rights`` are what the existing binding grants (e.g. read only).
    ``user_id`` is the person behind a Default/Admin Agent turn.
    """
    kind: str
    id: str
    user_id: str | None = None
    agent: str | None = None
    domain_id: str | None = None
    rights: tuple = ("read", "write")
    run_id: str | None = None
    turn_id: str | None = None

    def claims(self) -> dict:
        return {key: value for key, value in {
            "kind": self.kind, "id": self.id, "user_id": self.user_id, "agent": self.agent,
            "domain_id": self.domain_id, "rights": list(self.rights),
            "run_id": self.run_id, "turn_id": self.turn_id}.items() if value is not None}

    @classmethod
    def from_claims(cls, claims: dict) -> "Principal":
        return cls(kind=claims["kind"], id=claims["id"], user_id=claims.get("user_id"),
                   agent=claims.get("agent"), domain_id=claims.get("domain_id"),
                   rights=tuple(claims.get("rights", ())), run_id=claims.get("run_id"),
                   turn_id=claims.get("turn_id"))


def _platform_admin(store, user_id: str | None) -> bool:
    if not user_id:
        return False
    return any(r["role_name"] == "platform_admin" and r["domain_id"] is None
               and (r["expires_at"] is None or r["expires_at"] > time.time())
               for r in store.list_user_roles(user_id))


def _user_active(store, user_id: str) -> bool:
    try:
        return store.get_user(user_id).get("status") == "active"
    except (KeyError, ValueError):
        return False


def user_domain_permissions(store, user_id: str) -> dict[str, set[str]]:
    """Active member domains → effective permission names in that domain."""
    from .governance.rbac import effective_permissions
    global_permissions = effective_permissions(store, user_id, None)
    return {membership["domain_id"]: set(global_permissions)
            | effective_permissions(store, user_id, membership["domain_id"])
            for membership in store.list_memberships(user_id)}


def _human_view(store, user_id: str, policy: Policy) -> dict:
    view: dict = {}
    if not _user_active(store, user_id):
        return view
    domains = {d["id"]: d for d in store.list_domains()}
    if _platform_admin(store, user_id):
        for domain_id in domains:
            _merge(view, domain_id, ["manage"])
        if policy.platform_namespace:
            _merge(view, PLATFORM, ["manage"])
        return view
    for domain_id, permissions in user_domain_permissions(store, user_id).items():
        if domain_id not in domains:
            continue
        rights = ["read"]
        if any(name in permissions for name in policy.permission_rights.get("write", ())):
            rights.append("write")
        if any(name in permissions for name in policy.permission_rights.get("manage", ())):
            rights.append("manage")
        _merge(view, domain_id, rights)
    if policy.platform_namespace:
        _merge(view, PLATFORM, ["read"])
    return view


def _apply_domain_state(store, view: dict) -> dict:
    """A disabled domain's namespace is read-only for everyone (decision 7)."""
    states = {d["id"]: d.get("status", "active") for d in store.list_domains()}
    for namespace in list(view):
        if namespace != PLATFORM and states.get(namespace, "active") != "active":
            view[namespace] = ["read"]
    return view


def view_for(store, principal: Principal, policy: Policy) -> dict:
    """Return ``{"home": ns, "namespaces": {ns: [rights]}}`` for one package."""
    view: dict = {}
    home = principal.domain_id
    if principal.kind == "user":
        view = _human_view(store, principal.id, policy)
        home = home if home in view else next((ns for ns in view if ns != PLATFORM), None)
    elif principal.agent == "admin":
        # Platform administrators only; every namespace, writes must be explicit.
        if principal.user_id is None or _platform_admin(store, principal.user_id):
            for domain in store.list_domains():
                _merge(view, domain["id"], ["manage"])
            if policy.platform_namespace:
                _merge(view, PLATFORM, ["manage"])
        home = None
    elif principal.agent == "default":
        # On behalf of the conversation owner, limited to the conversation domain.
        if principal.user_id:
            human = _human_view(store, principal.user_id, policy)
            for namespace in (principal.domain_id, PLATFORM):
                if namespace in human:
                    _merge(view, namespace, [r for r in human[namespace] if RANK[r] <= RANK["write"]])
        elif principal.domain_id:  # trusted local path without accounts
            _merge(view, principal.domain_id, ["write"])
            if policy.platform_namespace:
                _merge(view, PLATFORM, ["read"])
    elif principal.agent == "repo":
        domain = principal.domain_id or default_domain_id(store)
        home = domain
        if domain:
            _merge(view, domain, [r for r in principal.rights if r in ("read", "write")] or ["read"])
        if policy.platform_namespace:
            _merge(view, PLATFORM, ["read"])
    if policy.platform_namespace is False:
        view.pop(PLATFORM, None)
    view = _apply_domain_state(store, view)
    result = {"home": home if home in view else None, "namespaces": view}
    # Package-declared custom permissions are reported for humans only, and only
    # where the member actually holds them in an active domain.
    if principal.kind == "user" and policy.custom:
        states = {d["id"]: d.get("status", "active") for d in store.list_domains()}
        permissions = {}
        if _platform_admin(store, principal.id):
            for namespace in view:
                if namespace != PLATFORM and states.get(namespace, "active") == "active":
                    permissions[namespace] = sorted(policy.custom)
        else:
            for domain_id, held in user_domain_permissions(store, principal.id).items():
                if domain_id in view and states.get(domain_id, "active") == "active":
                    names = sorted(set(policy.custom) & set(held))
                    if names:
                        permissions[domain_id] = names
        if permissions:
            result["permissions"] = permissions
    return result


def principal_for_chat(config, chat: dict, *, run_id=None, turn_id=None, installation=None,
                       rights=("read", "write")) -> Principal:
    """Principal for a web conversation turn (Admin, Default or repository Agent)."""
    target = chat["target"]
    if target == "admin":
        return Principal("agent", "admin", user_id=chat.get("owner_user_id"), agent="admin",
                         run_id=run_id, turn_id=turn_id)
    if target == "default":
        domain = chat.get("domain_id") or default_domain_id(control_store(config))
        return Principal("agent", "default", user_id=chat.get("owner_user_id"), agent="default",
                         domain_id=domain, run_id=run_id, turn_id=turn_id)
    item = installation or {}
    return Principal("agent", "repo:" + item.get("repo_id", target), agent="repo",
                     domain_id=item.get("domain_id"), rights=tuple(rights),
                     run_id=run_id, turn_id=turn_id)


def principal_for_run(installation: dict | None, *, actor: str = "agent", run_id=None,
                      rights=("read", "write")) -> Principal:
    if actor == "admin":
        return Principal("agent", "admin", agent="admin", run_id=run_id)
    item = installation or {}
    return Principal("agent", actor if actor != "agent" else "repo:" + item.get("repo_id", "unknown"),
                     agent="repo", domain_id=item.get("domain_id"), rights=tuple(rights), run_id=run_id)


def _repo_domain(config, repo_id: str) -> str | None:
    from .repositories import Repositories
    for item in Repositories(config).list():
        if item.get("repo_id") == repo_id:
            return item.get("domain_id")
    return None


def principal_for_actor(config, actor: str, *, turn_id=None, run_id=None) -> Principal:
    """Principal behind a legacy actor string (``admin``, ``default``,
    ``repo:<id>``, ``agent:<platform id>``), using the conversation turn for the
    owner and domain when there is one."""
    chat = None
    if turn_id:
        from .store import Store
        with Store(config.data).connection() as conn:
            row = conn.execute("SELECT c.* FROM conversation_turns t"
                               " JOIN conversations c ON c.id=t.conversation_id WHERE t.id=?",
                               (turn_id,)).fetchone()
        chat = dict(row) if row else None
    if actor in ("admin", "agent:admin"):
        return Principal("agent", "admin", agent="admin", user_id=(chat or {}).get("owner_user_id"),
                         run_id=run_id, turn_id=turn_id)
    if actor == "default":
        if chat:
            return principal_for_chat(config, {**chat, "target": "default"}, turn_id=turn_id)
        return Principal("agent", "default", agent="default",
                         domain_id=default_domain_id(control_store(config)), turn_id=turn_id)
    repo_id = None
    if actor.startswith("repo:"):
        repo_id = actor[5:]
    elif actor.startswith("agent:"):
        from .service_store import ServiceStore
        with ServiceStore(config.data).connection() as conn:
            row = conn.execute("SELECT source FROM agent_identity_sources WHERE agent_id=? AND source LIKE 'repo:%'",
                               (actor[6:],)).fetchone()
        repo_id = row[0][5:] if row else None
    domain = _repo_domain(config, repo_id) if repo_id else None
    return Principal("agent", actor, agent="repo", domain_id=domain, run_id=run_id, turn_id=turn_id)


# --------------------------------------------------------------------------- #
# Signing keys and v2 view grants
# --------------------------------------------------------------------------- #
def _key_file(config) -> Path:
    return state_dir(config) / "signing-key.pem"


def _private_key(config):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    path = _key_file(config)
    if not path.exists():
        key = Ed25519PrivateKey.generate()
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
        temporary = path.with_suffix(".tmp-" + secrets.token_hex(4))
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(pem)
        try:
            os.link(temporary, path)  # first writer wins under concurrent processes
        except FileExistsError:
            pass
        finally:
            temporary.unlink(missing_ok=True)
    return serialization.load_pem_private_key(path.read_bytes(), password=None)


def _raw_public(key) -> bytes:
    from cryptography.hazmat.primitives import serialization
    return key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def public_keys(config) -> dict:
    raw = _raw_public(_private_key(config))
    kid = hashlib.sha256(raw).hexdigest()[:16]
    return {"keys": [{"kty": "OKP", "crv": "Ed25519", "alg": "EdDSA", "use": "sig", "kid": kid,
                      "x": _b64(raw)}]}


def public_key_file(config) -> Path:
    """PEM public key handed to package processes at launch."""
    from cryptography.hazmat.primitives import serialization
    path = state_dir(config) / "public-key.pem"
    pem = _private_key(config).public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    if not path.exists() or path.read_bytes() != pem:
        temporary = path.with_suffix(".tmp-" + secrets.token_hex(4))
        temporary.write_bytes(pem)
        temporary.replace(path)
    return path


def issue_view_grant(config, package_id: str, principal: Principal, view: dict, *,
                     expires: float, revision: str | None = None) -> str:
    key = _private_key(config)
    kid = hashlib.sha256(_raw_public(key)).hexdigest()[:16]
    now = time.time()
    payload = {"v": 2, "iss": "agent-base", "aud": package_id, "jti": secrets.token_hex(12),
               "iat": int(now), "exp": min(float(expires), now + MAX_GRANT_SECONDS),
               "sub": principal.claims(), "view": {**view, "revision": revision}}
    header = {"alg": "EdDSA", "typ": GRANT_TYPE, "kid": kid}
    signing_input = _b64(_canonical(header)) + "." + _b64(_canonical(payload))
    signature = key.sign(signing_input.encode())
    return signing_input + "." + _b64(signature)


def is_view_grant(token: str) -> bool:
    try:
        header = json.loads(_unb64(token.split(".")[0]))
        return header.get("typ") == GRANT_TYPE
    except (ValueError, IndexError, UnicodeError):
        return False


def verify_view_grant(config, token: str, package_id: str | None = None) -> dict:
    """Platform-side verification; packages use the SDK with the public key."""
    from first_party._shared.python.namespaces import verify_grant
    return verify_grant(token, public_key_file(config).read_bytes(), audience=package_id)


# --------------------------------------------------------------------------- #
# Introspection
# --------------------------------------------------------------------------- #
def _run_live(config, run_id: str) -> bool:
    from .store import Store
    try:
        job = Store(Path(config.data)).get(run_id)
    except (ValueError, OSError):
        return False
    return job["status"] in {"preparing", "running", "verifying"} and not job["cancel_requested"] \
        and not (job.get("deadline") and time.time() >= job["deadline"])


def _turn_live(config, turn_id: str) -> bool:
    from .store import Store
    with Store(Path(config.data)).connection() as conn:
        row = conn.execute("SELECT status,cancel_requested FROM conversation_turns WHERE id=?",
                           (turn_id,)).fetchone()
    return bool(row) and row["status"] == "running" and not row["cancel_requested"]


def introspect(config, token: str, package_id: str) -> dict:
    """Is this grant still usable, and with which view (current ∩ issued)."""
    try:
        claims = verify_view_grant(config, token, package_id)
    except Exception as error:  # noqa: BLE001 - every failure is an inactive grant
        return {"active": False, "reason": str(error)[:200]}
    principal = Principal.from_claims(claims["sub"])
    if principal.run_id and not _run_live(config, principal.run_id):
        return {"active": False, "reason": "owning run has ended"}
    if principal.turn_id and not _turn_live(config, principal.turn_id):
        return {"active": False, "reason": "owning conversation turn has ended"}
    store = control_store(config)
    current = view_for(store, principal, policy_for(config, package_id))["namespaces"]
    issued = claims["view"].get("namespaces", {})
    narrowed = {}
    for namespace, rights in issued.items():
        allowed = [right for right in rights if right in current.get(namespace, [])]
        if allowed:
            narrowed[namespace] = allowed
    if not narrowed:
        return {"active": False, "reason": "no namespace remains in the caller's view"}
    return {"active": True, "sub": claims["sub"], "exp": claims["exp"],
            "view": {"home": claims["view"].get("home") if claims["view"].get("home") in narrowed else None,
                     "namespaces": narrowed,
                     "revision": registry(store)["revision"]}}


# --------------------------------------------------------------------------- #
# Desired-state push
# --------------------------------------------------------------------------- #
def _sync_state_file(config) -> Path:
    return state_dir(config) / "sync-state.json"


def sync_state(config) -> dict:
    try:
        return json.loads(_sync_state_file(config).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _record_sync(config, package_id: str, **fields) -> None:
    state = sync_state(config)
    state[package_id] = {**state.get(package_id, {}), **fields, "at": time.time()}
    temporary = _sync_state_file(config).with_suffix(".tmp-" + secrets.token_hex(4))
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(_sync_state_file(config))


def push_package(config, package, endpoint: str, control_token: str) -> dict:
    """POST the complete desired namespace set to one running package."""
    import httpx
    policy = parse_policy(package.manifest.get("namespaces"))
    if not policy.per_domain or not policy.sync_path:
        return {"skipped": True}
    desired = registry(control_store(config), platform_namespace=policy.platform_namespace)
    endpoint_path = package.manifest["service"]["runtime"].get("endpoint_path", "/mcp")
    url = endpoint.removesuffix(endpoint_path) + policy.sync_path
    try:
        with httpx.Client(timeout=5, trust_env=False) as client:
            response = client.post(url, json=desired, headers={"Authorization": "Bearer " + control_token})
            response.raise_for_status()
            applied = response.json().get("applied_revision")
        _record_sync(config, package.id, revision=desired["revision"], applied=applied, error=None)
        return {"revision": desired["revision"], "applied": applied}
    except Exception as error:  # noqa: BLE001 - recorded and retried on next change/start
        _record_sync(config, package.id, revision=desired["revision"], error=str(error)[:200])
        logging.getLogger(__name__).warning("namespace sync to %s failed: %s", package.id, error)
        return {"revision": desired["revision"], "error": str(error)[:200]}


def push_all(config) -> list[dict]:
    """Best-effort push to every running per-domain package (after domain changes)."""
    results = []
    try:
        from .mcp_packages import default_registry
        from .mcp_runtime import PackageRuntime
        packages = default_registry(config.data).enabled_packages()
    except Exception:  # noqa: BLE001
        return results
    for package in packages:
        if not parse_policy(package.manifest.get("namespaces")).sync_path:
            continue
        runtime = PackageRuntime(config, package)
        status = runtime.status()
        if status.get("state") != "healthy":
            continue
        results.append({"id": package.id, **push_package(config, package, status["endpoint"],
                                                          runtime.control_token())})
    return results


# --------------------------------------------------------------------------- #
# Shared helpers for first-party enforcement
# --------------------------------------------------------------------------- #
def check(view: dict | None, namespace: str | None, right: str, *, mode: str = "enforce") -> bool:
    """Return whether ``right`` is held; raise in enforce mode, report in shadow mode.

    A namespace outside the view is 404 so other domains cannot be probed; a
    visible namespace with too little right is 403.
    """
    if view is None:
        return True  # legacy caller without a view (mode none)
    rights = view.get("namespaces", {}).get(namespace)
    if rights and right in rights:
        return True
    if mode != "enforce":
        return False
    if not rights:
        raise NamespaceError("命名空间不存在或不可见", 404, "namespace_not_found")
    raise NamespaceError(f"缺少命名空间权限：{right}", 403, "namespace_forbidden")


# --------------------------------------------------------------------------- #
# HTTP contract (/api/mcp/v1)
# --------------------------------------------------------------------------- #
def _package_by_credential(config, package_id: str, header: str | None):
    """Authenticate a package process by its own control credential."""
    from .mcp_packages import default_registry
    from .mcp_runtime import PackageRuntime
    package = default_registry(config.data).packages.get(package_id)
    if package is None:
        raise NamespaceError("未知的 MCP 包", 404, "package_not_found")
    token = PackageRuntime(config, package).control_token()
    if not token or not header or not secrets.compare_digest(header, "Bearer " + token):
        raise NamespaceError("需要该包的控制凭据", 401, "unauthorized")
    return package


def register(app, config) -> None:
    from fastapi import Body, Depends, Request
    from fastapi.responses import JSONResponse, Response

    from .identity import Identity, get_page_identity

    @app.exception_handler(NamespaceError)
    async def namespace_error(request, error: NamespaceError):
        return JSONResponse({"detail": str(error), "code": error.code}, status_code=error.status,
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/mcp/v1/keys")
    def keys():
        """Public verification keys for v2 view grants."""
        return public_keys(config)

    @app.get("/api/mcp/v1/packages/{package_id}/namespaces")
    def package_namespaces(package_id: str, request: Request):
        package = _package_by_credential(config, package_id, request.headers.get("authorization"))
        policy = parse_policy(package.manifest.get("namespaces"))
        if not policy.per_domain:
            raise NamespaceError("该包未声明 per-domain 命名空间", 409, "namespaces_not_declared")
        desired = registry(control_store(config), platform_namespace=policy.platform_namespace)
        etag = '"' + desired["revision"] + '"'
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers={"ETag": etag})
        return JSONResponse(desired, headers={"ETag": etag, "Cache-Control": "no-store"})

    @app.post("/api/mcp/v1/grants/introspect")
    def grant_introspect(request: Request, body: dict = Body(...)):
        package_id = body.get("package_id")
        token = body.get("token")
        if not isinstance(package_id, str) or not isinstance(token, str):
            raise NamespaceError("需要 package_id 与 token", 400, "invalid_request")
        _package_by_credential(config, package_id, request.headers.get("authorization"))
        return JSONResponse(introspect(config, token, package_id), headers={"Cache-Control": "no-store"})

    @app.get("/api/mcp/v1/namespaces/me")
    def my_namespaces(package: str, identity: Identity = Depends(get_page_identity)):
        """The signed-in person's view of one package, for namespace pickers."""
        policy = policy_for(config, package)
        store = control_store(config)
        if not policy.per_domain:
            return {"mode": "none", "home": None, "namespaces": []}
        if identity.user_id is None:  # local bootstrap without accounts
            view = {"home": None, "namespaces": {item["id"]: ["manage"]
                    for item in registry(store, platform_namespace=policy.platform_namespace)["namespaces"]}}
        else:
            view = view_for(store, Principal("user", identity.user_id, domain_id=identity.current_domain),
                            policy)
        names = {item["id"]: item for item in
                 registry(store, platform_namespace=policy.platform_namespace)["namespaces"]}
        return {"mode": policy.mode, "enforcement": enforcement(config, package), "home": view["home"],
                "namespaces": [{**names[ns], "rights": rights}
                               for ns, rights in view["namespaces"].items() if ns in names]}
