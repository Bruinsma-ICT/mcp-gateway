# Configuring services

All services are defined in [`config/config.yaml`](../config/config.yaml). The file is the same for staging and production. Values that differ per environment (addresses, Entra IDs) come in through `${VARIABLE}` from `infra/<environment>.bicepparam`. Secrets are never stored in this file.

## Filling in header names

The Kaseya MCP servers expect the API credentials of the user on every request, as HTTP headers. `config/config.yaml` already contains the header names from Kaseya's official setup ([kaseya/mcp-servers](https://github.com/kaseya/mcp-servers)):

| Service | Headers | URL |
|---|---|---|
| Autotask | `UserName`, `Secret` (no integration code; the server supplies it) | your Autotask API host with `webservices` replaced by `mcp`, e.g. `https://mcp19.autotask.net/mcp` |
| IT Glue | `x-api-key` | `https://mcp.itglue.com/mcp` (NA), `https://mcp.eu.itglue.com/mcp` (EU), `https://mcp.au.itglue.com/mcp` (AU) |
| Datto RMM | `x-drmm-api-key`, `x-drmm-api-secret` | `https://mcp.<platform>.rmm.datto.com/mcp`, e.g. `merlot` for platform 2 |

Without valid credentials, Autotask responds with `username is missing or blank`. If a vendor changes its header names, update them here.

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
2. If the address differs per environment, use `${MY_SERVICE_URL}` in the YAML, add `MY_SERVICE_URL: readEnvironmentVariable('MY_SERVICE_URL', '')` to `appSettings` in both `infra/*.bicepparam` files (once, it is product code), and set the value per installation in its settings file. `infra/main.bicep` does not need to change.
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

## Security settings

The `security` section in `config/config.yaml` is optional. Without it, the defaults below apply.

| Setting | Default | Meaning |
|---|---|---|
| `admin_session_minutes` | `60` | How long an admin portal session lasts (5 to 720). After that the administrator signs in again via Entra (usually without typing anything), and the gateway checks the `Gateway.Admin` role again. A role you remove in Entra therefore stops working within this time. |
| `auth_failures_per_minute` | `30` | Failed authentications on `/mcp/...` per client IP per minute. Above this, the gateway answers HTTP 429 without checking the token. `0` turns it off. |
| `sign_ins_per_minute` | `20` | Starts of an admin sign-in (`/admin/login`) or a link flow (`/connect/...`) per client IP per minute. `0` turns it off. |

The client IP is the last entry in `X-Forwarded-For`, which Azure Container Apps adds. Clients cannot spoof it by sending their own header.

Every response also carries security headers: `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer` and, over HTTPS, `Strict-Transport-Security`. Pages of the admin portal also get a strict Content Security Policy (no inline scripts, no framing) and are not cached.

## Report pages

Copilot can only show text and tables. For a branded report, the gateway offers its own MCP service with one tool, `create_report`:

1. The agent gathers the data and calls `create_report` with a title, an optional accent word and subtitle, and the report body as HTML.
2. The gateway rebuilds that HTML from an allowlist. Only headings, paragraphs, lists, tables, key-figure tiles, status labels, bar charts and highlighted blocks survive, with a fixed set of classes; scripts, styles, links and images are removed. The tool description tells the agent exactly which elements to use.
3. The report is stored encrypted for the calling user and the tool returns a link: `https://<gateway>/<service>/<id>`.
4. Opening the link requires a Microsoft sign-in (the existing redirect URI `/auth/entra/callback`, nothing to add in Entra). Only the user who created the report can open it; others get "No access".
5. The page uses the branding (logo, `BRAND_PRIMARY_COLOR`, `BRAND_ACCENT_COLOR`, `BRAND_SURFACE_COLOR`, `BRAND_FONT_FAMILY`) and has a button to save it as PDF via the browser's print dialog.
6. Reports are deleted after `ttl_hours`; deleting a user in the admin portal also deletes their reports.

Settings in the `reports` section (or the `REPORTS_*` variables):

| Setting | Default | Meaning |
|---|---|---|
| `enabled` | `true` | Turn report pages on or off. |
| `service` | `report` | The MCP path: `/mcp/report`. Must not clash with a service name. |
| `ttl_hours` | `168` | Hours before a report is deleted (1 to 2160). |
| `print_label` | `Save as PDF` | Text of the print button. |
| `available_label` | `Available until {date}` | Text above the report. |
| `language` | `en` | Language of the page (`lang` attribute). |
| `footer` | `Confidential. Generated by {product} on {date}.` | Footer text. `{product}` and `{date}` are filled in. |

Add the tool in Copilot Studio like the other services, with server URL `https://<gateway>/mcp/report` and the same OAuth settings. The service needs no API credentials, so it does not appear in the admin portal.
