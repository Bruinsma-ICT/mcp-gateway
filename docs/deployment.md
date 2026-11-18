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
3. **Settings → Environments**: create `staging` and `production`.
   - `staging`: limit *Deployment branches and tags* to the branch `main`.
   - `production`: limit *Deployment branches and tags* to the tag pattern `v*` (lowercase). If your plan offers **Required reviewers**, turn it on too; for private repositories that requires GitHub Enterprise.
4. **Settings → Rules → Rulesets → New tag ruleset**: target `v*`, turn on *Restrict creations*, *Restrict updates* and *Restrict deletions*, and add *Repository admin* to the bypass list. Then only admins can create a release tag, and so only admins can deploy to production.

## 2. Entra ID: app registrations (per environment)

Create separate registrations for each environment, for example *MCP Gateway (staging)* and *MCP Gateway*.

**A. MCP Gateway**

| Setting | Value |
|---|---|
| Expose an API → Application ID URI | `api://<client-id>` |
| Scope | `mcp.access` (Admins and users) |
| App roles | `Gateway.Admin` (Users/Groups) |
| Authentication → Web redirect URIs | **after step 3**: the script prints both URIs at the end |
| Certificates & secrets | client secret; the bootstrap script asks for it |
| API permissions | Microsoft Graph → **Application** → `User.Read.All` → *Grant admin consent* |
| Enterprise app | *Assignment required* = Yes. Assign the users, and assign administrators the role `Gateway.Admin` |

Entra only lets you add the *Web* platform together with a redirect URI, so skip *Authentication* for now. The bootstrap script (step 3) prints the gateway address and both redirect URIs when it finishes. If you use a custom domain (step 6), you can enter the URIs with that domain right away.

**B. Copilot MCP Client**: client secret, API permission *MCP Gateway → mcp.access* with admin consent. The redirect URI follows in step 5.

Then prepare the **settings file** for this environment, outside the repository: copy [`infra/settings.example.env`](../infra/settings.example.env) to, for example, `~/mcp-gateway-staging.env` and fill in at least `ENTRA_CLIENT_ID` (from app A), `KEYVAULT_ADMIN_OBJECT_IDS` (the administrators group) and the MCP addresses, and optionally the branding (`BRAND_*`) and report texts (`REPORTS_*`). Nothing in it is secret, but it is your installation's data, so it does not go into the repository. The script in step 3 stores it as GitHub variables of the environment. Without a file, the script asks for the required values.

## 3. Link Azure and GitHub (script)

**Have these ready before you start:**
- the **client secret of app A** (step 2);
- a **GitHub classic token** with only `read:packages`, for Azure to pull the private image: <https://github.com/settings/tokens/new>. In the list of scopes, `read:packages` is the indented line under `write:packages`. If your organization uses SAML SSO, click *Configure SSO* next to the token and authorize the organization.

Run this in **Azure Cloud Shell (bash)** or locally with `az` and `gh`. Use an account with *Owner* on the subscription:

```bash
gh auth login
gh repo clone <owner>/mcp-gateway && cd mcp-gateway
SETTINGS_FILE=~/mcp-gateway-staging.env ./scripts/bootstrap-azure.sh staging <owner>/mcp-gateway westeurope
```

(In Cloud Shell, upload the settings file first with *Manage files → Upload*.) `gh auth login` lets you clone the private repository (GitHub no longer accepts passwords for Git) and lets the script set the GitHub variables.

The script:
1. **Checks first**: your Azure rights, the GitHub login, and the Azure resource providers (it registers missing ones and waits). It also notices leftovers of an earlier run, such as a Container Apps environment that got stuck, and offers to recreate it.
2. **Asks all questions at once**: the client secret and the GHCR token. It checks the token's scopes. After that it needs no input.
3. Creates the resource group (`rg-mcp-gateway-staging`; choose another name with `RESOURCE_GROUP=<name>` before the command).
4. Creates a deployment identity for GitHub with OIDC and grants it rights on that resource group.
5. Deploys the infrastructure (Key Vault, storage, Container Apps environment) and shows the progress with the elapsed time. A new Container Apps environment usually takes 10 to 30 minutes. If it stays in *Waiting* for more than 30 minutes (`ENV_TIMEOUT_MIN`), the script stops with advice.
6. Stores the secrets in Key Vault: it generates the encryption and session keys and stores the client secret and GHCR token.
7. Sets the GitHub variables (or prints them if `gh` is not available).

At the end it prints the **gateway address**, the **two redirect URIs** to add to app A, and the next step.

**If the session drops** (Cloud Shell disconnects after about 20 minutes without input), run the same command again. Deployments keep running in Azure, and the script continues where it was: it waits for a deployment that is still running and skips everything that already exists.

**Image public instead of a token**: if you make the package public, no token is needed; answer `n` when the script asks whether the image is private. The image contains no secrets.

## 4. First deployment

In GitHub, go to *Actions → Deploy → Run workflow* on `main`, or push a commit. The pipeline:
1. runs lint, tests, Bicep validation and a test build of the image;
2. builds and pushes `ghcr.io/<owner>/mcp-gateway:sha-<commit>` (job *Image*);
3. deploys to staging (job *Staging*) and waits until `/health` reports the new version (step *Smoke test*).

Make sure the redirect URIs the script printed are added to app A (step 2) before you sign in to `/admin`.

## 5. Copilot Studio (a separate agent per environment)

1. Agent → **Tools → Add a tool → New tool → Model Context Protocol**.
2. Server URL: `https://<gateway>/mcp/autotask`, `/mcp/itglue` and `/mcp/datto-rmm`, plus `/mcp/report` for branded report pages (see [configuration.md](configuration.md#report-pages)).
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

Then set `CUSTOM_DOMAIN` and `CUSTOM_DOMAIN_CERTIFICATE_ID` in your settings file and upload it with `./scripts/set-settings.sh staging <owner>/mcp-gateway <file>` (or set both as GitHub variables of the environment). If you skip this, the next deployment removes the domain binding again. Also update the redirect URIs in Entra.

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

## Changing settings later

Edit your settings file and upload it again, then start a deployment (*Actions → Deploy → Run workflow*):

```bash
./scripts/set-settings.sh staging <owner>/mcp-gateway ~/mcp-gateway-staging.env
```

An empty value removes the variable, so the default applies again. For a single value you can also use GitHub: *Settings → Environments → staging → Variables*. If `ENTRA_TENANT_ID` or `ENTRA_CLIENT_ID` is missing, the deployment stops in the step *Load installation settings* and says which one.

## Troubleshooting

**`AADSTS700213: No matching federated identity record found` in the step *Log in to Azure*.** GitHub presents a different OIDC subject than the one registered in Entra. Organizations with immutable subject claims send the owner and repository IDs, for example `repo:Contoso@123/mcp-gateway@456:environment:staging`. The bootstrap script registers both forms when `gh` is logged in. Otherwise, add the subject from the error yourself:

```bash
APP_ID=$(az ad app list --display-name github-<owner>-mcp-gateway-<environment> --query "[0].appId" -o tsv)
az ad app federated-credential create --id $APP_ID --parameters '{"name":"github-<environment>-ids","issuer":"https://token.actions.githubusercontent.com","subject":"<subject from the error>","audiences":["api://AzureADTokenExchange"]}'
```

Then click *Re-run failed jobs*.

**The Container Apps environment stays in *Waiting*.** Some regions, West Europe in particular, regularly run short of capacity for new Container Apps environments. Run the script again and let it recreate the environment, or use another region with a new resource group (`RESOURCE_GROUP=<new name> ./scripts/bootstrap-azure.sh <environment> <owner>/mcp-gateway <region>`).

## Important

- **Never change or delete `token-encryption-key`.** Without this key, the stored API credentials are unreadable. That is why the production Key Vault has purge protection.
- **Backup**: the file share `gateway-data` has a 14-day soft delete. For production, consider also turning on *Azure Backup for Files*.
- **Exactly one replica**: SQLite supports one instance. During a deployment, two revisions run side by side for a moment. For this workload that is not a problem.
