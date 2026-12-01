# SSO / OIDC 独立目录

本目录集中内网统一登录（OSS/OIDC）相关实现，是内外网代码同步时的**唯一差异目录**。

- `oidc.py`：PKCE、HS256 JWT、JWK 等协议原语。
- `browser_login.py`：OIDC Relying Party（授权码 + PKCE + userinfo）。
- `web.py`：`/api/auth/oss/browser/*` 路由与回调页。
- `config.py`：`[oss]` 配置解析。
- `mock_oss.py`：本地演示用 OIDC Provider（假目录、假密钥，不用于生产）。

同步约定：

1. 内网版本可以整体替换本目录（例如换成 RS256/JWKS、不同门户地址、不同回调校验）；
2. 其他目录只能通过 `agent_base.sso` 的公开入口引用，不要直接改本目录以外的 OIDC 逻辑；
3. 替换后至少运行 `tests/test_oss_oidc.py`、`tests/test_governance_oss.py`、`tests/test_web_auth.py`。

已知未决项：回调页对 `error_description` 的转义、真实 RS256 支持、state 与浏览器绑定，
按产品要求后续在本目录集中修改。
