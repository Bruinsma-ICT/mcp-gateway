# Initial setup

Go through these steps for **staging** first. Once staging works, repeat them for **production**. Each environment gets its own resource group, Key Vault and app registrations. A test on staging never touches production data.

Are you deploying the gateway for your own organization? Read [whitelabel.md](whitelabel.md) first. It lists the names, branding and services you configure.

## 1. GitHub repository

1. Create a **private** repository, for example `<your-organization>/mcp-gateway`, and push this code:
   ```bash
   git remote add origin https://github.com/<owner>/mcp-gateway.git
   git push -u origin main
   ```
   The first push already starts the deployment. It fails until step 4 is done; that is expected.
2. **Settings → Branches**: set up branch protection on `main`. Require a pull request and require the checks *Lint and tests*, *Validate Bicep* and *Build image (no push)* to pass.
3. **Settings → Environments**: create `staging` and `production`. On `production`, turn on **Required reviewers** (for example yourself and a colleague) and limit *Deployment branches and tags* to tags `v*`.

## 2. Entra ID: app registrations (per environment)

Create separate registrations for each environment, for example *MCP Gateway (staging)* and *MCP Gateway*.

**A. MCP Gateway**

| Setting | Value |
|---|---|
| Expose an API → Application ID URI | `api://<client-id>` |
| Scope | `mcp.access` (Admins and users) |
| App roles | `Gateway.Admin` (Users/Groups) |
| Authentication → Web redirect URIs | `https://<gateway>/admin/callback` and `https://<gateway>/auth/entra/callback` |
| Certificates & secrets | client secret; the bootstrap script asks for it |
| API permissions | Microsoft Graph → **Application** → `User.Read.All` → *Grant admin consent* |
| Enterprise app | *Assignment required* = Yes. Assign the users, and assign administrators the role `Gateway.Admin` |

You only know the gateway address (`<gateway>`) after the first deployment: `https://<namePrefix>-stg.<…>.westeurope.azurecontainerapps.io`. You can also pick a custom domain first (see step 6).

**B. Copilot MCP Client**: client secret, API permission *MCP Gateway → mcp.access* with admin consent. The redirect URI follows in step 5.

In `infra/<environment>.bicepparam`, fill in `entraTenantId`, `entraClientId` (from app A), `namePrefix`, and in `appSettings` the MCP addresses and optionally the branding (`BRAND_*`). For `keyVaultAdminObjectIds`, enter the object ID of the administrators group. Commit this; it contains no secrets.

## 3. Link Azure and GitHub (script)

Run this in **Azure Cloud Shell (bash)** or locally with `az` (and optionally `gh`). Use an account with *Owner* on the subscription:

```bash
git clone https://github.com/<owner>/mcp-gateway.git && cd mcp-gateway
./scripts/bootstrap-azure.sh staging <owner>/mcp-gateway westeurope
```

The script:
- creates `rg-mcp-gateway-staging` (choose another name with `RESOURCE_GROUP=<name>` before the command);
- creates a deployment identity for GitHub with OIDC (only for environment `staging`) and grants it rights on that resource group;
- deploys the infrastructure without the app (Key Vault, storage, Container Apps environment);
- stores the secrets in Key Vault: it generates the encryption key and session key, and asks for the Entra client secret and the GHCR token;
- sets the GitHub variables. If `gh` is not signed in, the script prints them so you can enter them yourself under *Settings → Environments → staging*.

**GHCR token**: the image is in the private GitHub Container Registry. Azure needs a *classic* Personal Access Token with **only** `read:packages`, preferably from a separate service account. If you make the package public, no token is needed. In that case, answer `N` when the script asks (prompts use `[y/N]`). The image contains no secrets.

## 4. First deployment

In GitHub, go to *Actions → Deploy → Run workflow* on `main`, or push a commit. The pipeline:
1. runs lint, tests, Bicep validation and a test build of the image;
2. builds and pushes `ghcr.io/<owner>/mcp-gateway:sha-<commit>` (job *Image*);
3. deploys to staging (job *Staging*) and waits until `/health` reports the new version (step *Smoke test*).

The address is in the summary of the workflow run. Add it to the redirect URIs of app A (step 2).

## 5. Copilot Studio (a separate agent per environment)

1. Agent → **Tools → Add a tool → New tool → Model Context Protocol**.
2. Server URL: `https://<gateway>/mcp/autotask`, `/mcp/itglue` and `/mcp/datto-rmm`.
3. **OAuth 2.0 → Manual**:
   - Client ID and secret: app B
   - Authorization URL: `https://login.microsoftonline.com/<tenant>/oauth2/v2.0/authorize`
   - Token and Refresh URL: `https://login.microsoftonline.com/<tenant>/oauth2/v2.0/token`
   - Scopes: `api://<client-id-A>/mcp.access offline_access`
4. Add the redirect URL that Copilot Studio shows to app B.

> The Copilot Studio menus change often. Search for "MCP" if the names differ.

## 6. Custom domain (optional)

```bash
RG=rg-mcp-gateway-staging; APP=mcpgw-stg; DOMAIN=mcp-gateway-staging.contoso.com   # APP = <namePrefix>-stg
az containerapp show -g $RG -n $APP --query properties.customDomainVerificationId -o tsv
# DNS: CNAME  $DOMAIN -> <defaultHostname>   and   TXT asuid.$DOMAIN -> <verificationId>
az containerapp hostname add  -g $RG -n $APP --hostname $DOMAIN
az containerapp hostname bind -g $RG -n $APP --hostname $DOMAIN --environment cae-$APP --validation-method CNAME
az containerapp env certificate list -g $RG -n cae-$APP --query "[].id" -o tsv
```

Then set `customDomain` and `customDomainCertificateId` in the bicepparam and commit. If you skip this, the next deployment removes the domain binding again. Also update the redirect URIs in Entra.

## 7. Production

Repeat steps 2 to 6 for `production`:

```bash
./scripts/bootstrap-azure.sh production <owner>/mcp-gateway westeurope
```

To create a release:

```bash
git tag v1.0.0 && git push origin v1.0.0
```

After approval in GitHub (job *Production*), the same image goes to production.

## Important

- **Never change or delete `token-encryption-key`.** Without this key, the stored API credentials are unreadable. That is why the production Key Vault has purge protection.
- **Backup**: the file share `gateway-data` has a 14-day soft delete. For production, consider also turning on *Azure Backup for Files*.
- **Exactly one replica**: SQLite supports one instance. During a deployment, two revisions run side by side for a moment. For this workload that is not a problem.
