# Deploying for your own organization (whitelabel)

The gateway contains no organization-specific data. Each organization, or an MSP on behalf of a customer, deploys its own instance in its **own** Azure and Entra tenant. You configure the name, logo, colors, services, resource names and domain. You do not change the code.

## What you can configure per organization

| What | Where | Example |
|---|---|---|
| Name, logo, color, support text, time zone | `appSettings` (`BRAND_*`) in `infra/<environment>.bicepparam` | `BRAND_ORGANIZATION: 'Contoso'` |
| MCP server addresses | `appSettings` in `infra/<environment>.bicepparam` | `ITGLUE_MCP_URL: 'https://…/mcp'` |
| Services, fields and headers | `config/config.yaml` (or `gatewayConfigYaml`, see below) | an extra service `n-able` |
| Azure resource names | `namePrefix` in `infra/<environment>.bicepparam` | `'contosogw'` → `contosogw-prd`, `kv-contosogw-prd-…` |
| Resource group | `RESOURCE_GROUP=…` for `scripts/bootstrap-azure.sh` | `rg-contoso-mcp-production` |
| Tenant, app registration | `entraTenantId`, `entraClientId` in the bicepparam | |
| Custom domain | `customDomain` in the bicepparam | `mcp.contoso.com` |
| Administrator role name, scope | `entra.admin_role`, `entra.required_scope` in `config/config.yaml` | |

## Branding

All `BRAND_*` settings are optional. If you leave them out, the gateway is called "MCP Gateway" and uses the default color.

| Variable | Meaning | Default |
|---|---|---|
| `BRAND_PRODUCT_NAME` | product name in the portal and messages | `MCP Gateway` |
| `BRAND_ORGANIZATION` | organization name, shown after the product name | empty |
| `BRAND_LOGO_URL` | logo in the top left (`https://…` or `data:image/…`) | none |
| `BRAND_ACCENT_COLOR` | main color, light theme (hex) | `#1f5fbf` |
| `BRAND_ACCENT_COLOR_DARK` | main color, dark theme (hex) | `#6aa0ff` |
| `BRAND_PRIMARY_COLOR` | primary color for headings, table headers and buttons; the accent color then becomes a detail color (hex) | the accent color |
| `BRAND_SURFACE_COLOR` | light tiles and table rows in report pages (hex) | `#f5f7fa` |
| `BRAND_FONT_FAMILY` | font stack for report pages, e.g. `'Segoe UI', sans-serif` | system font |
| `BRAND_FONT_CSS_URL` | optional `https://` stylesheet that loads that font, for example an Adobe Fonts kit (needs a web licence) | none |
| `BRAND_EMAIL_PLACEHOLDER` | example email address when adding a user | `name@organization.com` |
| `BRAND_SUPPORT_TEXT` | text at the bottom of the admin portal | empty |
| `BRAND_SUPPORT_URL` | link behind that text (`https://…` or `mailto:…`) | empty |
| `BRAND_TIMEZONE` | time zone for times in the portal, audit log and reports | `Europe/Amsterdam` |
| `BRAND_DATE_FORMAT` | date format (strftime), e.g. `%m/%d/%Y %I:%M %p` or `%d.%m.%Y %H:%M` | `%d-%m-%Y %H:%M` |

The name appears in:
- the header and title of the admin portal and of the link pages;
- the server name Copilot sees when a service is not linked yet, for example *Autotask (MCP Gateway Contoso)*;
- the header and footer of report pages (see *Report pages* in [configuration.md](configuration.md));
- the client name the gateway uses to register with OAuth vendors (change it with `branding.client_name` in `config/config.yaml`).

At startup, the gateway validates the values: a color must be a hex code, a URL must start with `https://`, and the time zone must exist. If something is wrong, the gateway does not start and the log shows the reason.

## Two ways to deploy

**A. Your own copy of the repository (recommended).** Fork or copy this repository to your own GitHub organization and follow [deployment.md](deployment.md). The pipeline builds the image in your own `ghcr.io/<owner>/mcp-gateway`. Your own `config/config.yaml` is then part of the image. You get updates by merging the upstream repository.

**B. A shared image with your own configuration.** Use another party's image and supply your own services without building. Set this in the bicepparam:

```bicep
param imageRepository = 'ghcr.io/<vendor>/mcp-gateway'
param gatewayConfigYaml = loadTextContent('../config/config.yaml')
```

The YAML is passed as a Container Apps secret to the variable `MCPGW_CONFIG_YAML` and replaces the configuration in the image. This also works locally or in another environment: set `MCPGW_CONFIG_YAML` to the content, or `MCPGW_CONFIG` to the path of a mounted file.

## What each organization arranges itself

- An Azure subscription and the app registrations in its own Entra tenant (step 2 of [deployment.md](deployment.md)).
- Its own API users with the vendors. The gateway shares nothing between organizations: each instance has its own database, Key Vault and encryption key.
- Its own Copilot Studio agent that points to its own gateway address.

## Limitations

- One instance serves one Entra tenant. For multiple customers, deploy one instance per customer, each in its own resource group.
