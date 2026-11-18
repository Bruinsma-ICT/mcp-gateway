# Changelog

## [Unreleased]
### Changed
- **Installation settings are no longer in the repository.** `infra/*.bicepparam` read every installation value (Entra IDs, Key Vault admins, resource prefix, MCP URLs, branding, report texts, custom domain, log level) from environment variables, which the deploy pipeline fills from the GitHub variables of the environment. Share the repository as it is; each installation keeps its own settings. Migrate by uploading your values with `scripts/set-settings.sh` before deploying this version.
- `keyVaultAdminObjectIds` in Bicep is now a comma-separated string; empty app settings are no longer passed to the app.
- Bicep: `autotaskMcpUrl`, `itglueMcpUrl` and `dattoRmmMcpUrl` are replaced by the generic object `appSettings`. Update existing bicepparam files.
- No more references to a specific organization in code, tests and documentation.
- All code, UI, messages and documentation are now in English. Audit log actions are recorded with English names; existing entries keep their Dutch names.
- CI job names changed (Lint and tests, Validate Bicep, Build image (no push)); update branch protection required checks.

### Added
- `scripts/set-settings.sh` and `infra/settings.example.env`; `bootstrap-azure.sh` takes `SETTINGS_FILE`, reuses existing GitHub variables and asks only for missing required values.
- Report pages: the built-in MCP service `/mcp/report` with the tool `create_report`. The agent sends a report as a fixed HTML vocabulary; the gateway sanitizes it, stores it encrypted, and returns a link that only that user can open after a Microsoft sign-in. The page uses the branding and can be saved as PDF. Settings in the new `reports` section.
- Branding: `primary_color`, `surface_color`, `font_family` and `font_css_url`. With a primary color, portal buttons use it and the accent color becomes a detail color.
- Branding: `date_format` for dates in the portal and reports.
- Whitelabel: name, logo, colors, support text and time zone are configurable through `branding` in `config/config.yaml` or `BRAND_*` variables. See `docs/whitelabel.md`.
- `MCPGW_CONFIG_YAML` and Bicep parameter `gatewayConfigYaml`: supply your own configuration without building your own image.
- Bicep parameter `namePrefix` for resource names, and `RESOURCE_GROUP` in the bootstrap script.
- Security headers on every response (`X-Frame-Options`, `X-Content-Type-Options`, `Referrer-Policy`, HSTS) and a strict Content Security Policy on admin portal pages. Inline scripts moved to `/static/portal.js`.
- Rate limiting per client IP on failed MCP authentications and on sign-in/link starts (HTTP 429). Configurable in the new `security` section.

- `bootstrap-azure.sh` is smoother: it checks placeholders, rights, GitHub login and resource providers first, asks all questions up front (and validates the GHCR token), shows deployment progress with elapsed time, recovers from a stuck Container Apps environment or an interrupted run, and ends with the gateway address and the redirect URIs for Entra.

- `bootstrap-azure.sh` also registers the ID-based OIDC subject (`repo:owner@id/repo@id:environment:…`) that GitHub sends when immutable subject claims are on; without it, *Log in to Azure* failed with AADSTS700213.

### Fixed
- Admin portal: saving a form after the session expired led, after signing in again, to "Method Not Allowed". The portal now returns to the user's page and says the change was not saved.

### Security
- Admin portal sessions now last 60 minutes instead of 8 hours (`security.admin_session_minutes`). The `Gateway.Admin` role is re-checked at every new sign-in, so a revoked role stops working within that time.

## [2.0.0]
### Added
- Admin portal (`/admin`): link, test and unlink API credentials per service for each user, plus an audit log.
- Generic credential injection through headers or query parameters, configured in `config/config.yaml`.
- Services Autotask, IT Glue and Datto RMM.
- GitHub Actions: CI, deployment to staging on `main`, to production on tag `v*`.
- Infrastructure as code (Bicep) and a bootstrap script per environment.

## [1.0.0]
- First version: OAuth proxy to the vendors' MCP servers.
