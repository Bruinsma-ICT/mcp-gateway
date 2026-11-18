# MCP Gateway for Microsoft Copilot

This gateway lets the users of an organization use MCP servers such as **Autotask, IT Glue and Datto RMM** in Microsoft Copilot (Copilot Studio, Teams, M365 Copilot). In an admin portal, you link each user to the right API user.

The gateway is **whitelabel**: each organization deploys it in its own Azure tenant, with its own name, logo, colors, services and domain, without changing the code. See [docs/whitelabel.md](docs/whitelabel.md).

```
User in Copilot ──(Entra ID)──► MCP Gateway ──(API credentials of that user)──► Autotask / IT Glue / Datto RMM MCP
                                     │
                                     └── /admin  admin portal (Entra sign-in, role Gateway.Admin)
```

* **Copilot** only knows Entra ID. It never sees the API credentials.
* **Admin portal** (`/admin`): look up users, enter API credentials per service, test, unlink, and view an audit log.
* **Generic**: the fields and headers a service uses are defined in [`config/config.yaml`](config/config.yaml). You add a new MCP without changing code.
* **Whitelabel**: name, logo, colors, report texts, MCP addresses and resource names are installation settings, stored as GitHub variables of each environment, not in the repository. Share the repository as it is.
* **Secure**: API credentials are stored encrypted, secrets live in Key Vault, GitHub signs in to Azure with OIDC (no passwords), and the portal is protected against CSRF.

## Environments

| Environment | When | Image tag |
|---|---|---|
| **staging** | every push/merge to `main` | `sha-<commit>` and `staging` |
| **production** | git tag `vX.Y.Z` on a commit that is already on staging, after approval | the same image, plus `vX.Y.Z` and `production` |

Production gets exactly the image that was tested on staging. Nothing is rebuilt.

## Repository

```
mcpgw/                 application (Starlette)
  templates/           admin portal HTML
config/config.yaml     services, fields and headers (no secrets)
infra/                 Bicep: Container Apps, Key Vault, storage, identity
  staging.bicepparam   per environment; values come from the installation settings
  production.bicepparam
  settings.example.env all installation settings, as a template
scripts/bootstrap-azure.sh   one-time setup per environment
scripts/set-settings.sh      upload an installation's settings to GitHub
.github/workflows/     CI, image build, deployment
tests/                 integration tests with fake Entra, fake Graph and fake vendors
docs/                  deployment, configuration, development workflow
```

## Getting started

0. **Deploy for your own organization**: [docs/whitelabel.md](docs/whitelabel.md)
1. **Initial setup** (once per environment): [docs/deployment.md](docs/deployment.md)
2. **Configure header names and services**: [docs/configuration.md](docs/configuration.md)
3. **Day-to-day workflow** (branches, releases, rollback): [docs/development-workflow.md](docs/development-workflow.md)

## Local development

```bash
python -m venv .venv && . .venv/bin/activate       # Windows: .venv\Scripts\activate
pip install -r requirements.txt -r requirements-dev.txt
pytest && ruff check .

cp .env.example .env                                # fill in; keys via: python -m mcpgw.cli genkeys
set -a; . ./.env; set +a
uvicorn mcpgw:app_from_env --factory --port 8080 --reload
```
