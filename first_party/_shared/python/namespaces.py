"""MCP-side namespace SDK: verify view grants, enforce rights, follow the registry.

Self-contained on purpose: it imports nothing from ``agent_base`` so third-party
MCP servers can vendor it. Contract: docs/McpNamespaceDesign.md §4.

Launch environment given to per-domain packages by the platform:

* ``AGENT_BASE_NAMESPACE_PUBLIC_KEY`` - path of the platform Ed25519 public key (PEM);
* ``AGENT_BASE_PLATFORM_URL`` - loopback platform URL, when a web server runs;
* ``AGENT_BASE_NAMESPACE_MODE`` - ``shadow`` or ``enforce``.

The package authenticates registry and introspection calls with its own
control credential (``<data>/service-token``).
"""
from __future__ import annotations

import base64
import json
import os
import threading
import time

PLATFORM = "platform"
RIGHTS = ("read", "write", "manage")
GRANT_TYPE = "agent-base-ns+jwt"


class NamespaceDenied(Exception):
    """404 namespace_not_found (invisible) or 403 namespace_forbidden (too little right)."""

    def __init__(self, message: str, status: int, code: str):
        super().__init__(message)
        self.status = status
        self.code = code


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def verify_grant(token: str, public_key_pem: bytes, *, audience: str | None = None) -> dict:
    """Verify a v2 view grant and return its claims (``sub``, ``view``, ``exp`` ...)."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.serialization import load_pem_public_key
    try:
        header_b64, payload_b64, signature_b64 = token.split(".")
        header = json.loads(_unb64(header_b64))
        if header.get("alg") != "EdDSA" or header.get("typ") != GRANT_TYPE:
            raise ValueError("unsupported grant header")
        load_pem_public_key(public_key_pem).verify(_unb64(signature_b64),
                                                   (header_b64 + "." + payload_b64).encode())
        claims = json.loads(_unb64(payload_b64))
    except (ValueError, InvalidSignature, UnicodeError, TypeError) as error:
        raise NamespaceDenied("授权无效", 401, "grant_invalid") from error
    if claims.get("v") != 2 or claims.get("iss") != "agent-base":
        raise NamespaceDenied("授权无效", 401, "grant_invalid")
    if audience is not None and claims.get("aud") != audience:
        raise NamespaceDenied("授权不属于本服务", 401, "grant_invalid")
    if float(claims.get("exp", 0)) <= time.time():
        raise NamespaceDenied("授权已过期", 401, "grant_invalid")
    if not isinstance(claims.get("view", {}).get("namespaces"), dict):
        raise NamespaceDenied("授权缺少命名空间视图", 401, "grant_invalid")
    return claims


def visible(view: dict) -> list[str]:
    return list(view.get("namespaces", {}))


def resolve(view: dict, requested: str | None, *, registry: dict | None = None,
            explicit: bool = False) -> str:
    """Turn a tool's ``namespace`` argument (id or code) into a namespace id.

    Missing argument falls back to the view's home; ``explicit=True`` (for
    Admin writes) refuses that fallback.
    """
    if requested in (None, ""):
        if explicit or not view.get("home"):
            raise NamespaceDenied("请显式指定 namespace", 400, "namespace_required")
        return view["home"]
    if requested in view.get("namespaces", {}):
        return requested
    for item in (registry or {}).get("namespaces", []):
        if item.get("code") == requested and item["id"] in view.get("namespaces", {}):
            return item["id"]
    raise NamespaceDenied("命名空间不存在或不可见", 404, "namespace_not_found")


def require(view: dict, namespace: str, right: str) -> None:
    rights = view.get("namespaces", {}).get(namespace)
    if not rights:
        raise NamespaceDenied("命名空间不存在或不可见", 404, "namespace_not_found")
    if right not in rights:
        raise NamespaceDenied(f"缺少命名空间权限：{right}", 403, "namespace_forbidden")


class Enforcer:
    """Shadow/enforce wrapper: in shadow mode a denial is reported, not raised."""

    def __init__(self, mode: str | None = None, on_shadow_deny=None):
        self.mode = mode or os.environ.get("AGENT_BASE_NAMESPACE_MODE", "shadow")
        self.on_shadow_deny = on_shadow_deny

    @property
    def enforcing(self) -> bool:
        return self.mode == "enforce"

    def require(self, view: dict | None, namespace: str | None, right: str, **context) -> bool:
        if view is None:
            return True
        try:
            require(view, namespace, right)
            return True
        except NamespaceDenied as denied:
            if self.enforcing:
                raise
            if self.on_shadow_deny:
                self.on_shadow_deny({"namespace": namespace, "right": right, "code": denied.code, **context})
            return False


class PlatformClient:
    """Registry pull (ETag) and grant introspection over the platform HTTP API."""

    def __init__(self, package_id: str, credential: str, base_url: str | None = None,
                 *, introspect_ttl: float = 10.0):
        self.package_id = package_id
        self.credential = credential
        self.base_url = (base_url or os.environ.get("AGENT_BASE_PLATFORM_URL") or "").rstrip("/")
        self.introspect_ttl = introspect_ttl
        self._registry: dict | None = None
        self._cache: dict[str, tuple[float, dict]] = {}
        self._lock = threading.Lock()

    @property
    def available(self) -> bool:
        return bool(self.base_url)

    def _client(self):
        import httpx
        return httpx.Client(timeout=5, trust_env=False,
                            headers={"Authorization": "Bearer " + self.credential})

    def registry(self, *, refresh: bool = False) -> dict | None:
        if not self.available:
            return self._registry
        with self._lock:
            if self._registry is not None and not refresh:
                return self._registry
            headers = {"If-None-Match": '"' + self._registry["revision"] + '"'} if self._registry else {}
            with self._client() as client:
                response = client.get(f"{self.base_url}/api/mcp/v1/packages/{self.package_id}/namespaces",
                                      headers=headers)
            if response.status_code != 304:
                response.raise_for_status()
                self._registry = response.json()
            return self._registry

    def accept(self, desired: dict) -> dict:
        """Record a pushed desired state (call from the package's sync route)."""
        if not isinstance(desired, dict) or not isinstance(desired.get("namespaces"), list):
            raise NamespaceDenied("命名空间清单格式错误", 400, "invalid_registry")
        with self._lock:
            self._registry = desired
        return {"applied_revision": desired.get("revision")}

    def introspect(self, token: str) -> dict:
        """Live check for writes; cached briefly. Without a platform URL, the
        signed expiry is the only bound (``{"active": True, "offline": True}``)."""
        if not self.available:
            return {"active": True, "offline": True}
        now = time.time()
        cached = self._cache.get(token)
        if cached and now - cached[0] < self.introspect_ttl:
            return cached[1]
        with self._client() as client:
            response = client.post(f"{self.base_url}/api/mcp/v1/grants/introspect",
                                   json={"package_id": self.package_id, "token": token})
        response.raise_for_status()
        result = response.json()
        self._cache[token] = (now, result)
        if len(self._cache) > 1024:
            self._cache.clear()
        return result
