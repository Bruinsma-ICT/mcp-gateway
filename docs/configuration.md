# Configuring services

All services are defined in [`config/config.yaml`](../config/config.yaml). The file is the same for staging and production. Values that differ per environment (addresses, Entra IDs) come in through `${VARIABLE}` from `infra/<environment>.bicepparam`. Secrets are never stored in this file.

## Filling in header names

Autotask (`https://mcp19.autotask.net/mcp`) expects API credentials on every request. Without them, the server responds with `username is missing or blank`. You can find the exact header names in the connector settings in Claude. Replace the lines marked `FILL IN` with those names. Do the same for IT Glue and Datto RMM.

```yaml
autotask:
  display_name: Autotask
  upstream_url: ${AUTOTASK_MCP_URL:-https://mcp19.autotask.net/mcp}
  auth:
    type: credentials
    fields:                                   # fields in the admin portal
      - name: username
        label: API username
        help: Email address of the API-only resource in Autotask
      - name: secret
        label: Secret
        secret: true                          # never shown again
    headers:                                  # what the gateway sends upstream
      <HeaderName>: "{username}"
      <HeaderName>: "{secret}"
```

Options in `headers` and `query`:

| Template | Result |
|---|---|
| `"{field}"` | the value of the field |
| `"Bearer {token}"` | fixed text plus the value |
| `"Basic {basic:user:secret}"` | Basic auth, base64 of `user:secret` |
| `"{b64:field}"` | the value in base64 |

At startup, the gateway checks that every template refers only to existing fields. A test does the same in CI.

## Adding a service

1. Add a block under `services:`. The name (for example `n-able`) sets the path `/mcp/n-able`.
2. If the address differs per environment, use `${MY_SERVICE_URL}` in the YAML and set `MY_SERVICE_URL` in `appSettings` in both bicepparam files. `infra/main.bicep` does not need to change.
3. Open a pull request. After the merge, the service is on staging and shows up as a column in the admin portal.
4. Add the tool to the Copilot Studio agent.

## MCP servers with OAuth

Configure a service that uses OAuth (such as MCP servers that only allow Claude and ChatGPT) like this:

```yaml
other-service:
  upstream_url: https://mcp.example.com/mcp
  auth:
    type: oauth
    oauth: {}        # automatic discovery + Dynamic Client Registration
```

Users link such a service themselves through a link in Copilot. This only works if the vendor accepts the redirect URI `https://<gateway>/oauth/callback`. If it does not, ask the vendor for a fixed client and fill in `oauth.client_id` and `client_secret`.
