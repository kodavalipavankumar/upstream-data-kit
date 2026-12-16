# Independent training connector

This Worker serves only the synthetic glossary and reference in tools.json. It has no Snowflake credentials, production route, live business data or general SQL tool. Scope `dev:training:read` permits exact lookups. The Cloudflare OAuth provider handles DCR, PKCE, consent binding, refresh and revocation. Consent requires the private operator key and the exact `https://identity.snowflake.com/oauth2/callback` redirect. Snowflake also registers its HTTPS complete-secret aliases.

## Reproduce the Worker

Use Node 24, PowerShell 7 on Windows and one personal Workers Free account. Install the locked dependencies in this directory. During the first deployment, enable the free workers.dev subdomain in the account if it has none. The deployment script refuses an existing unrelated script name. Keep its local configuration and Windows-protected credential out of the repository.

```powershell
npm ci --ignore-scripts
npm run check
$env:CHECK_EXPIRY='yes'
npm test
$env:npm_config_prefix=(Get-Location).Path
$env:CLOUDFLARE_AUTH_USE_KEYRING='true'
./node_modules/.bin/wrangler.cmd login --use-keyring --scopes account:read user:read workers_kv:write workers_scripts:write
./deploy.ps1
```

The script binds a project KV namespace, stores a random key as a Worker secret with a local DPAPI copy and runs the HTTPS probe. The probe takes the operator key on standard input. It rejects an unregistered redirect, a bad operator key and missing or invalid bearer tokens. It checks the complete advertised schemas, calls both tools, waits through token expiry, refreshes, revokes and checks the rejection. Keep both the issuer and the KV namespace stable across upgrades. The local workerd test uses isolated KV and supplies no evidence of hosted operation.

## Connect the DEV lab

Use the existing guarded operator session with the worker origin from `ops.remote_mcp.origin_from_config`. Call `configure(admin, target, origin)` once against the intended DEV release. It creates a resource-specific EXTERNAL_MCP integration and a matching external MCP server. The independent synthetic test in `exercise` requires a restricted validator and builder. It pins a dedicated training agent, checks the exact provider and Snowflake account callbacks, and verifies both tool outcomes in the originating session. For the operator key, decrypt the local DPAPI file inside the authorized operator process. Never log the authorization URL, callback query, key or token. Keep all data sent to this endpoint synthetic. Check the remote result separately from managed MCP and native agent evaluations.

Disable the API integration to stop connector access. Rotate the operator key via the Worker secret and the local protected copy together. Revoking a client grant invalidates its credentials. Keep Workers logs off and use an independent deployment for any other environment.

### Tool contract checks

The Worker validates both discovery and every call against a pinned SHA-256 of the ordered schemas from `ai.mcp.contracts`. A cached tool name does not authorize dispatch if any schema changed. The client probe can exercise a temporary restricted deployment with the `drift` argument. A drift run succeeds only if an authenticated list request and a previously valid call both return JSON-RPC error -32003 without results and the token is revoked. Restore the reviewed Worker and run the full probe after the test. Keep operator credentials in the local encrypted binding and pass the key to the probe over standard input.

The Worker also checks a second digest over every synthetic value and contract. The agent evidence checker verifies both exact values, inputs, server names, operation identifiers and tool results. The Python transport rejects any argument outside the three reviewed lookups before transmission. Use the deployed origin in the protected `wrangler.local.toml` file. On a separate trusted host set `OILGAS_MCP_ORIGIN` to that exact origin without a trailing slash. A mismatch fails closed. The probe CLI reads the local configuration before sending credentials.

The optional WSGI introspection adapter requires a trusted authorization service with a supported introspection endpoint, a matching issuer and the exact Worker audience. Configure `OILGAS_MCP_ISSUER` and `OILGAS_MCP_INTROSPECTION` on that restricted host only. The deployed Worker handles its own OAuth verification through the provider library and does not need the WSGI adapter. Never send the operator key to an introspection endpoint.

The authenticated Python clients use the shared allowance policy and `OILGAS_ALLOWANCE_BINDING`. The independent Worker request uses the `mcp` feature. The managed Agent request uses the `agent` feature. A trusted caller that already reserved the complete request can supply the matching active local lease as `hold` to avoid another reservation. Configure the approved Snowflake host in `SNOWFLAKE_HOST` if it differs from the default account hostname.
