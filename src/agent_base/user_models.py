"""Per-user OpenAI-compatible model endpoints for web conversations.

A signed-in user may route their own new conversations to an endpoint they
control (for example a model server on their workstation, exposed to a network
segment the Agent Base host can reach). Without a saved, enabled setting the
global ``agent-base.toml`` runtime is used unchanged.

Boundaries:

* The API key is stored only in ``user-models.sqlite`` (file mode 0600) and is
  never returned by any API, written to a conversation spec, prompt or log.
* Each turn reads the route and API key together. Changing the route affects
  the next turn of existing conversations. Disabled or missing settings use
  the conversation's platform model.
* The executor hands the key to the CLI process only, under the scrubbed
  provider alias, exactly like a configured ``[providers.*]`` credential.
"""
from __future__ import annotations

import json
import sqlite3
import ssl
import time
from contextlib import contextmanager
from pathlib import Path

from .config import parse_providers, validate_selection
from .engines import USER_CREDENTIAL_ENV, USER_ENDPOINT_URL_ENV

USER_PROVIDER = "user-endpoint"
USER_APIS = ("openai-completions", "openai-responses")
MAX_KEY_BYTES = 4096


class UserModels:
    def __init__(self, config):
        self.config = config
        self.file = Path(config.data) / "user-models.sqlite"
        self.file.parent.mkdir(parents=True, exist_ok=True)
        fresh = not self.file.exists()
        with self.connection() as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS user_models(
                user_id TEXT PRIMARY KEY, enabled INTEGER NOT NULL, api TEXT NOT NULL,
                base_url TEXT NOT NULL, model TEXT NOT NULL, api_key TEXT,
                context_window INTEGER, max_tokens INTEGER, updated REAL NOT NULL)""")
        if fresh:
            try:
                self.file.chmod(0o600)
            except OSError:
                pass

    @contextmanager
    def connection(self):
        conn = sqlite3.connect(self.file, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _row(self, user_id):
        if not user_id:
            return None
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM user_models WHERE user_id=?", (user_id,)).fetchone()
        return dict(row) if row else None

    def public(self, user_id) -> dict:
        """The caller-visible view; the key is reported only as present or absent."""
        row = self._row(user_id)
        default = {"provider": self.config.runtime.get("provider", "deepseek-official"),
                   "model": self.config.runtime.get("model")}
        if not row:
            return {"configured": False, "enabled": False, "default": default}
        return {"configured": True, "enabled": bool(row["enabled"]), "api": row["api"],
                "base_url": row["base_url"], "model": row["model"],
                "has_api_key": bool(row["api_key"]), "context_window": row["context_window"],
                "max_tokens": row["max_tokens"], "updated": row["updated"], "default": default}

    @staticmethod
    def _definition(api, base_url, model, *, has_key, context_window=None, max_tokens=None) -> dict:
        entry = {"id": model}
        if context_window:
            entry["context_window"] = context_window
        if max_tokens:
            entry["max_tokens"] = max_tokens
        definition = {"api": api, "base_url": base_url, "display_name": "个人模型端点", "models": [entry]}
        if has_key:
            definition["api_key_env"] = USER_CREDENTIAL_ENV
        # Reuse the configuration validator: same URL, model and field rules.
        return parse_providers({USER_PROVIDER: definition})[USER_PROVIDER]

    def save(self, user_id, *, enabled=True, api="openai-completions", base_url, model,
             api_key=None, context_window=None, max_tokens=None) -> dict:
        """Upsert. ``api_key=None`` keeps the stored key; ``""`` clears it."""
        if not user_id:
            raise ValueError("需要登录账号后才能保存个人模型设置")
        if api not in USER_APIS:
            raise ValueError(f"协议只支持 {', '.join(USER_APIS)}")
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValueError("请填写 base_url")
        if not isinstance(model, str) or not model.strip():
            raise ValueError("请填写模型 ID")
        base_url, model = base_url.strip().rstrip("/"), model.strip()
        if api_key is not None:
            if not isinstance(api_key, str) or len(api_key.encode()) > MAX_KEY_BYTES or any(c in api_key for c in "\r\n\0"):
                raise ValueError("API key 格式不正确")
        definition = self._definition(api, base_url, model, has_key=False,
                                      context_window=context_window, max_tokens=max_tokens)
        validate_selection({"engine": "dsh", "provider": USER_PROVIDER, "model": model,
                            "providers": {USER_PROVIDER: definition}})
        with self.connection() as conn:
            conn.execute("""INSERT INTO user_models VALUES(?,?,?,?,?,?,?,?,?)
                ON CONFLICT(user_id) DO UPDATE SET enabled=excluded.enabled, api=excluded.api,
                    base_url=excluded.base_url, model=excluded.model,
                    api_key=CASE WHEN ? AND user_models.base_url=excluded.base_url
                                 THEN user_models.api_key ELSE excluded.api_key END,
                    context_window=excluded.context_window, max_tokens=excluded.max_tokens, updated=excluded.updated""",
                         (user_id, int(bool(enabled)), api, definition["base_url"], model, (api_key or "").strip() or None,
                          context_window, max_tokens, time.time(), api_key is None))
        return self.public(user_id)

    def delete(self, user_id) -> dict:
        with self.connection() as conn:
            conn.execute("DELETE FROM user_models WHERE user_id=?", (user_id,))
        return self.public(user_id)

    def turn_settings(self, user_id, base: dict) -> tuple[dict, dict[str, str]]:
        """Resolve one turn's route and CLI environment from the same row."""
        row = self._row(user_id)
        if not row or not row["enabled"]:
            return base, {}
        if USER_PROVIDER in (base.get("providers") or {}):
            raise ValueError(f"全局配置已占用 provider 名 {USER_PROVIDER}，无法启用个人模型端点")
        definition = self._definition(row["api"], row["base_url"], row["model"], has_key=bool(row["api_key"]),
                                      context_window=row["context_window"], max_tokens=row["max_tokens"])
        runtime = {**base, "provider": USER_PROVIDER, "model": row["model"],
                   "providers": {**(base.get("providers") or {}), USER_PROVIDER: definition},
                   "user_endpoint": True}
        # A custom route has no declared reasoning levels; dsh uses the model default.
        runtime.pop("effort", None)
        validate_selection(runtime)
        environment = {USER_ENDPOINT_URL_ENV: row["base_url"]}
        if row["api_key"]:
            environment[USER_CREDENTIAL_ENV] = row["api_key"]
        return runtime, environment

    def probe(self, user_id, *, api=None, base_url=None, api_key=None) -> dict:
        """List models from ``GET {base_url}/models`` as reachable from this server."""
        import httpx
        row = self._row(user_id) or {}
        base_url = (base_url or row.get("base_url") or "").strip().rstrip("/")
        key = api_key.strip() if api_key is not None else None
        if api_key is None and base_url == row.get("base_url"):
            key = row.get("api_key")
        self._definition(api or row.get("api") or "openai-completions", base_url, "probe", has_key=False)
        headers = {"Accept": "application/json"}
        if key:
            headers["Authorization"] = "Bearer " + key
        try:
            # trust_env=False: the user's endpoint is reached directly, never via
            # the host's proxy settings; no redirects so the target stays fixed.
            with httpx.Client(timeout=8, trust_env=False, follow_redirects=False,
                              verify=ssl.create_default_context()) as client:
                response = client.get(base_url + "/models", headers=headers)
        except httpx.HTTPError as error:
            raise ValueError(f"无法从服务器连接该端点：{type(error).__name__}") from None
        if response.status_code in (401, 403):
            raise ValueError("端点拒绝访问：请检查 API key")
        if response.status_code >= 400:
            raise ValueError(f"端点返回 HTTP {response.status_code}")
        try:
            payload = json.loads(response.content[:1024 * 1024])
            models = sorted({str(item["id"]) for item in payload.get("data", []) if isinstance(item, dict) and item.get("id")})
        except (ValueError, AttributeError, TypeError):
            raise ValueError("端点 /models 响应不是 OpenAI 兼容格式") from None
        return {"reachable": True, "models": models[:500]}
