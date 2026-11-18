#!/usr/bin/env bash
# One-time setup of a single environment (staging or production).
# Run in Azure Cloud Shell (bash) or locally with the az CLI (and optionally the gh CLI).
#
#   ./scripts/bootstrap-azure.sh staging    <github-owner>/<repo> [location]
#   ./scripts/bootstrap-azure.sh production <github-owner>/<repo> [location]
#
# Optional environment variables:
#   RESOURCE_GROUP   name of the resource group (default rg-mcp-gateway-<environment>)
#   GATEWAY_APP      name of the gateway's Entra app registration, only used in prompts (default "MCP Gateway")
#   ENV_TIMEOUT_MIN  minutes to wait for the Container Apps environment before giving advice (default 30)
#   SETTINGS_FILE    installation settings (KEY=value, see infra/settings.example.env); keep it outside the repo
#
# Installation settings (Entra IDs, MCP URLs, branding, report texts) are not stored in the repository but as
# GitHub variables of the environment. The script takes them from SETTINGS_FILE, then from the GitHub variables
# of an earlier run, and asks for required ones that are still missing. Change them later with
# scripts/set-settings.sh.
#
# What it does:
#   1. checks: Azure login and rights, GitHub login, resource providers, and leftovers of an earlier run
#      (a stuck environment or a deployment that is still running)
#   2. asks ALL questions up front; after that it runs without input
#   3. resource group
#   4. deployment identity for GitHub Actions (OIDC, no passwords in GitHub)
#   5. infrastructure without the app (Key Vault, storage, Container Apps environment), with progress
#   6. secrets in Key Vault (only the ones that do not exist yet)
#   7. GitHub environment variables (Azure link and installation settings)
#   and finally prints the gateway address, the redirect URIs for Entra and the next step.
#
# Safe to re-run: if the session drops (for example a Cloud Shell timeout), run it again and it
# continues where it was. Deployments run in Azure and keep going while the script is not running.
set -euo pipefail

usage() { echo "Usage: $0 <staging|production> <owner/repo> [location, default westeurope]"; exit 1; }
ENV_NAME="${1:-}"; REPO="${2:-}"; LOCATION="${3:-westeurope}"
[[ "$ENV_NAME" == "staging" || "$ENV_NAME" == "production" ]] || usage
[[ "$REPO" == */* ]] || usage

cd "$(dirname "$0")/.."
PARAMS="infra/${ENV_NAME}.bicepparam"
SHORT=$([[ "$ENV_NAME" == "production" ]] && echo prd || echo stg)

# Installation settings: SETTINGS_FILE first, GitHub variables of an earlier run second (step 1), questions last.
declare -A S=()
if [[ -n "${SETTINGS_FILE:-}" ]]; then
  [[ -f "$SETTINGS_FILE" ]] || { echo "SETTINGS_FILE not found: $SETTINGS_FILE"; exit 1; }
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%$'\r'}"
    [[ "$line" =~ ^([A-Z][A-Z0-9_]*)=(.*)$ ]] && S[${BASH_REMATCH[1]}]="${BASH_REMATCH[2]}"
  done < "$SETTINGS_FILE"
fi
set_names() {
  PREFIX=$(echo "${S[NAME_PREFIX]:-mcpgw}" | tr '[:upper:]' '[:lower:]')
  APP="${PREFIX}-${SHORT}"
  CAE="cae-${APP}"
}
set_names
RG="${RESOURCE_GROUP:-rg-mcp-gateway-${ENV_NAME}}"
GATEWAY_APP="${GATEWAY_APP:-MCP Gateway}"
ENV_TIMEOUT_MIN="${ENV_TIMEOUT_MIN:-30}"
PROVIDERS=(Microsoft.App Microsoft.ContainerService Microsoft.OperationalInsights Microsoft.KeyVault
           Microsoft.Storage Microsoft.ManagedIdentity)

step() { echo; echo "==> $*"; }
info() { echo "    $*"; }
warn() { echo "    ! $*"; }
die()  { echo; echo "ERROR: $*" >&2; exit 1; }
ask_yes() { local a; read -r -p "    $1 [y/N] " a; [[ "$a" =~ ^[yY]$ ]]; }
ask_no()  { local a; read -r -p "    $1 [Y/n] " a; [[ ! "$a" =~ ^[nN]$ ]]; }
minutes() { echo $(( ($(date +%s) - $1) / 60 )); }
env_state() {
  az resource show -g "$RG" -n "$CAE" --resource-type Microsoft.App/managedEnvironments \
    --query properties.provisioningState -o tsv 2>/dev/null || echo "-"
}

# ----------------------------------------------------------------------------- 1. checks
step "1/7 Checks"
[[ -f "$PARAMS" ]] || die "$PARAMS not found. Run the script from a clone of the repository."

az account show -o none 2>/dev/null || die "Not logged in to Azure. Run 'az login' first."
SUB_ID=$(az account show --query id -o tsv)
TENANT_ID=$(az account show --query tenantId -o tsv)
ME=$(az ad signed-in-user show --query id -o tsv)
info "Subscription:  $(az account show --query name -o tsv) ($SUB_ID)"

roles=$(az role assignment list --assignee "$ME" --scope "/subscriptions/$SUB_ID" --include-inherited \
          --include-groups --query "[].roleDefinitionName" -o tsv 2>/dev/null || true)
if ! grep -qxE "Owner|User Access Administrator" <<<"$roles"; then
  warn "Your account does not seem to be Owner on this subscription. Creating role assignments may fail."
  ask_yes "Continue anyway?" || exit 1
fi

existing_loc=$(az group show -n "$RG" --query location -o tsv 2>/dev/null || true)
if [[ -n "$existing_loc" && "$existing_loc" != "$LOCATION" ]]; then
  die "Resource group $RG already exists in '$existing_loc', not '$LOCATION'. All resources follow the resource
       group's region. For another region, use a new resource group, for example:
       RESOURCE_GROUP=${RG}-${LOCATION} $0 $ENV_NAME $REPO $LOCATION"
fi

GH_OK=0
if command -v gh >/dev/null; then
  if ! gh auth status >/dev/null 2>&1; then
    warn "The GitHub CLI is not logged in. Without it, you set the GitHub variables yourself at the end."
    if ask_no "Log in to GitHub now?"; then gh auth login; fi
  fi
  gh auth status >/dev/null 2>&1 && GH_OK=1
fi
[[ $GH_OK == 1 ]] && info "GitHub CLI:    logged in as $(gh api user --jq .login 2>/dev/null || echo '?')" \
                  || info "GitHub CLI:    not available; the variables are printed at the end"
if [[ $GH_OK == 1 ]]; then
  while IFS=$'\t' read -r k v; do
    [[ -n "$k" && "$k" != AZURE_* && "$k" != GHCR_PULL_USERNAME && -z "${S[$k]+x}" ]] && S[$k]="$v"
  done < <(gh variable list --env "$ENV_NAME" --repo "$REPO" --json name,value -q '.[] | [.name, .value] | @tsv' 2>/dev/null || true)
fi
[[ -n "${S[ENTRA_TENANT_ID]:-}" ]] || S[ENTRA_TENANT_ID]="$TENANT_ID"
set_names
info "Environment:   $ENV_NAME  →  resource group $RG in $LOCATION, app $APP"
info "Settings:      ${#S[@]} installation settings${SETTINGS_FILE:+ (from $SETTINGS_FILE)}"

missing=()
for p in "${PROVIDERS[@]}"; do
  [[ "$(az provider show -n "$p" --query registrationState -o tsv 2>/dev/null)" == "Registered" ]] || missing+=("$p")
done
if (( ${#missing[@]} )); then
  info "Registering resource providers: ${missing[*]}"
  for p in "${missing[@]}"; do az provider register -n "$p" -o none; done
  start=$(date +%s)
  for p in "${missing[@]}"; do
    until [[ "$(az provider show -n "$p" --query registrationState -o tsv)" == "Registered" ]]; do
      (( $(minutes "$start") < 15 )) || die "Resource provider $p is still not registered after 15 minutes."
      sleep 15
    done
  done
  info "Resource providers registered ($(minutes "$start") min)"
else
  info "Resource providers: all registered"
fi

RUNNING=""
if [[ -n "$existing_loc" ]]; then
  RUNNING=$(az deployment group list -g "$RG" --query "[?properties.provisioningState=='Running'].name | [0]" -o tsv 2>/dev/null || true)
  [[ "$RUNNING" == "None" ]] && RUNNING=""
  state=$(env_state)
  case "$state" in
    Failed|Canceled)
      warn "The Container Apps environment $CAE is in state '$state' from an earlier run."
      if ask_no "Delete it and create it again? (it contains no apps yet)"; then DELETE_ENV=1; fi ;;
    Waiting|InProgress)
      warn "The Container Apps environment $CAE is still in state '$state' from an earlier run."
      warn "Normally that takes 10 to 30 minutes. If it has been much longer, it is probably stuck."
      if ask_yes "Delete it and create it again?"; then DELETE_ENV=1; fi ;;
  esac
  if [[ -n "$RUNNING" && -z "${DELETE_ENV:-}" ]]; then
    info "Deployment '$RUNNING' from an earlier run is still running; the script will wait for it."
  fi
fi

# ----------------------------------------------------------------------------- 2. questions
step "2/7 Questions (after this, everything runs without input)"
GUID='^[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$'
FIRST_SETUP=0; [[ -n "${S[ENTRA_CLIENT_ID]:-}" ]] || FIRST_SETUP=1
while [[ ! "${S[ENTRA_CLIENT_ID]:-}" =~ $GUID ]]; do
  read -r -p "    Application (client) ID of app registration '$GATEWAY_APP' ($ENV_NAME): " v; S[ENTRA_CLIENT_ID]="$v"
done
if [[ $FIRST_SETUP == 1 && -z "${S[KEYVAULT_ADMIN_OBJECT_IDS]+x}" ]]; then
  read -r -p "    Object ID of the admin group for Key Vault (Enter to skip): " v; S[KEYVAULT_ADMIN_OBJECT_IDS]="$v"
fi
# MCP URLs without a default in config/config.yaml are required
for var in $(grep -oE '\$\{[A-Z0-9_]+_MCP_URL\}' config/config.yaml | tr -d '${}' | sort -u); do
  until [[ "${S[$var]:-}" == https://* ]]; do
    read -r -p "    $var (https://…/mcp): " v; S[$var]="$v"
  done
done
for k in "${!S[@]}"; do export "$k=${S[$k]}"; done
KV=$(az keyvault list -g "$RG" --query "[?starts_with(name,'kv-')].name | [0]" -o tsv 2>/dev/null || true)
[[ "$KV" == "None" ]] && KV=""
kv_has() { [[ -n "$KV" ]] && az keyvault secret show --vault-name "$KV" -n "$1" --query id -o tsv >/dev/null 2>&1; }

ENTRA_SECRET=""
if kv_has entra-client-secret; then
  info "Client secret of '$GATEWAY_APP' is already in Key Vault."
else
  while [[ -z "$ENTRA_SECRET" ]]; do
    read -r -s -p "    Client secret of app registration '$GATEWAY_APP' ($ENV_NAME) (input hidden): " ENTRA_SECRET; echo
  done
fi

GHCR_USER=""; GHCR_TOKEN=""
if ask_no "Is the container image in ghcr.io private? (it is, unless you made the package public)"; then
  default_user=$([[ $GH_OK == 1 ]] && gh api user --jq .login 2>/dev/null || true)
  read -r -p "    GitHub username for pulling the image${default_user:+ [$default_user]}: " GHCR_USER
  GHCR_USER="${GHCR_USER:-$default_user}"
  [[ -n "$GHCR_USER" ]] || die "A GitHub username is needed for a private image."
  if kv_has ghcr-pull-token; then
    info "GHCR token is already in Key Vault."
  else
    info "Needs a *classic* token with only 'read:packages': https://github.com/settings/tokens/new"
    while :; do
      read -r -s -p "    Classic token of $GHCR_USER (input hidden): " GHCR_TOKEN; echo
      scopes=$(curl -fsS -o /dev/null -D - -H "Authorization: token $GHCR_TOKEN" https://api.github.com/user 2>/dev/null \
                 | tr -d '\r' | sed -n 's/^[Xx]-[Oo][Aa]uth-[Ss]copes: *//p' || true)
      if [[ -z "$scopes" ]]; then
        warn "GitHub does not accept this token, or it is not a classic token. Try again."
      elif ! grep -q "read:packages\|write:packages" <<<"$scopes"; then
        warn "This token has no 'read:packages' (it has: $scopes). Try again."
      else
        [[ "$scopes" == "read:packages" ]] || warn "This token has more rights than needed ($scopes). Only 'read:packages' is enough."
        break
      fi
    done
    info "If your organization uses SAML SSO, also click 'Configure SSO' next to the token and authorize the organization."
  fi
fi

info "All questions answered. The rest runs without input and can take 10 to 30 minutes."
info "If the session drops, run the same command again; it continues where it was."

# ----------------------------------------------------------------------------- 3. resource group
step "3/7 Resource group $RG"
az group create -n "$RG" -l "$LOCATION" --tags app=mcp-gateway environment="$ENV_NAME" -o none
RG_ID=$(az group show -n "$RG" --query id -o tsv)

# ----------------------------------------------------------------------------- 4. deployment identity
step "4/7 Deployment identity for GitHub Actions"
APP_NAME="github-${REPO//\//-}-${ENV_NAME}"
APP_ID=$(az ad app list --display-name "$APP_NAME" --query "[0].appId" -o tsv)
if [[ -z "$APP_ID" || "$APP_ID" == "None" ]]; then
  APP_ID=$(az ad app create --display-name "$APP_NAME" --query appId -o tsv)
  az ad sp create --id "$APP_ID" -o none
  info "Created app registration $APP_NAME"
fi
SP_ID=$(az ad sp show --id "$APP_ID" --query id -o tsv)
# GitHub sends the OIDC subject either by name (repo:owner/repo:...) or, when immutable subject
# claims are on, with the owner and repository IDs (repo:owner@123/repo@456:...). Register both.
existing_subjects=$(az ad app federated-credential list --id "$APP_ID" --query "[].subject" -o tsv)
add_subject() {  # <credential name> <subject>
  grep -qxF "$2" <<<"$existing_subjects" && return 0
  az ad app federated-credential create --id "$APP_ID" --parameters "{
    \"name\": \"$1\",
    \"issuer\": \"https://token.actions.githubusercontent.com\",
    \"subject\": \"$2\",
    \"audiences\": [\"api://AzureADTokenExchange\"]
  }" -o none
  info "Federated credential: $2"
}
add_subject "github-${ENV_NAME}" "repo:${REPO}:environment:${ENV_NAME}"
IDS=""
[[ $GH_OK == 1 ]] && IDS=$(gh api "repos/${REPO}" --jq '"\(.owner.id) \(.id)"' 2>/dev/null || true)
if [[ "$IDS" =~ ^[0-9]+\ [0-9]+$ ]]; then
  read -r OWNER_ID REPO_ID <<<"$IDS"
  add_subject "github-${ENV_NAME}-ids" "repo:${REPO%%/*}@${OWNER_ID}/${REPO#*/}@${REPO_ID}:environment:${ENV_NAME}"
else
  warn "Could not read the repository IDs from GitHub (gh not available). If the first deployment fails with"
  warn "AADSTS700213, add the subject from the error as a federated credential (docs/deployment.md, troubleshooting)."
fi
for role in "Contributor" "Role Based Access Control Administrator"; do
  az role assignment create --assignee-object-id "$SP_ID" --assignee-principal-type ServicePrincipal \
    --role "$role" --scope "$RG_ID" -o none 2>/dev/null || true
done
info "$APP_NAME may deploy to $RG (Contributor + RBAC administration)"

# ----------------------------------------------------------------------------- 5. infrastructure
step "5/7 Infrastructure (Key Vault, storage, Container Apps environment)"
if [[ -n "${DELETE_ENV:-}" ]]; then
  info "Deleting $CAE… (can take 5 to 10 minutes)"
  az resource delete -g "$RG" -n "$CAE" --resource-type Microsoft.App/managedEnvironments -o none
  RUNNING=""
fi
if [[ -n "$RUNNING" ]]; then
  DEPLOYMENT="$RUNNING"
else
  DEPLOYMENT="bootstrap-$(date +%s)"
  IMAGE_TAG="" az deployment group create -g "$RG" -n "$DEPLOYMENT" --no-wait \
    --template-file infra/main.bicep --parameters "$PARAMS" -o none
fi
info "Deployment: $DEPLOYMENT (also visible in the portal under $RG → Deployments)"

start=$(date +%s); last=""
while :; do
  dstate=$(az deployment group show -g "$RG" -n "$DEPLOYMENT" --query properties.provisioningState -o tsv 2>/dev/null || echo "Starting")
  estate=$(env_state)
  line="deployment: $dstate, environment: $estate"
  if [[ "$line" != "$last" ]] || (( ($(date +%s) - start) % 300 < 30 )); then
    info "$(printf '%3d min' "$(minutes "$start")")  $line"; last="$line"
  fi
  case "$dstate" in
    Succeeded) break ;;
    Failed|Canceled)
      echo
      az deployment operation group list -g "$RG" -n "$DEPLOYMENT" \
        --query "[?properties.provisioningState=='Failed'].{resource:properties.targetResource.resourceName, error:properties.statusMessage.error.message}" -o table || true
      die "The deployment failed (see above). Fix the cause and run the script again." ;;
  esac
  if [[ "$estate" == "Waiting" || "$estate" == "InProgress" ]] && (( $(minutes "$start") >= ENV_TIMEOUT_MIN )); then
    die "The Container Apps environment has been '$estate' for $ENV_TIMEOUT_MIN minutes; it is probably stuck.
       Options:
         - Check Azure Service Health for Container Apps in $LOCATION.
         - Run the script again and answer 'y' to delete and recreate the environment.
         - Use another region with a new resource group, for example:
           RESOURCE_GROUP=${RG}-swe $0 $ENV_NAME $REPO swedencentral"
  fi
  sleep 30
done
KV=$(az deployment group show -g "$RG" -n "$DEPLOYMENT" --query properties.outputs.keyVaultName.value -o tsv)
HOST=$(az deployment group show -g "$RG" -n "$DEPLOYMENT" --query properties.outputs.defaultHostname.value -o tsv)
GATEWAY_URL=$(az deployment group show -g "$RG" -n "$DEPLOYMENT" --query properties.outputs.appUrl.value -o tsv)
info "Ready after $(minutes "$start") min. Key Vault: $KV"

# ----------------------------------------------------------------------------- 6. secrets
step "6/7 Secrets in $KV"
KV_ID=$(az keyvault show -n "$KV" --query id -o tsv)
az role assignment create --assignee-object-id "$ME" --assignee-principal-type User \
  --role "Key Vault Secrets Officer" --scope "$KV_ID" -o none 2>/dev/null || true
kv_set() {
  for i in $(seq 1 18); do
    az keyvault secret set --vault-name "$KV" -n "$1" --value "$2" -o none 2>/dev/null && { info "Stored $1"; return 0; }
    info "waiting for Key Vault permissions ($i/18)…"; sleep 10
  done
  die "Could not store $1 in $KV."
}
fernet_key() { openssl rand -base64 32 | tr '+/' '-_'; }
kv_has token-encryption-key || kv_set token-encryption-key "$(fernet_key)"
kv_has session-secret       || kv_set session-secret "$(openssl rand -base64 48 | tr -d '\n')"
[[ -z "$ENTRA_SECRET" ]] || kv_has entra-client-secret || kv_set entra-client-secret "$ENTRA_SECRET"
[[ -z "$GHCR_TOKEN" ]]   || kv_has ghcr-pull-token     || kv_set ghcr-pull-token "$GHCR_TOKEN"
unset ENTRA_SECRET GHCR_TOKEN
info "Never change token-encryption-key: stored API credentials would become unreadable."

# ----------------------------------------------------------------------------- 7. GitHub
step "7/7 GitHub environment '$ENV_NAME'"
declare -A VARS=(
  [AZURE_CLIENT_ID]="$APP_ID" [AZURE_TENANT_ID]="$TENANT_ID"
  [AZURE_SUBSCRIPTION_ID]="$SUB_ID" [AZURE_RESOURCE_GROUP]="$RG"
  [GHCR_PULL_USERNAME]="$GHCR_USER"
)
for k in "${!S[@]}"; do [[ -n "${S[$k]}" ]] && VARS[$k]="${S[$k]}"; done
if [[ $GH_OK == 1 ]]; then
  gh api -X PUT "repos/${REPO}/environments/${ENV_NAME}" >/dev/null
  for k in "${!VARS[@]}"; do
    [[ -n "${VARS[$k]}" ]] && printf '%s' "${VARS[$k]}" | gh variable set "$k" --env "$ENV_NAME" --repo "$REPO" >/dev/null
  done
  info "${#VARS[@]} variables set in GitHub. Change installation settings later with scripts/set-settings.sh."
else
  info "Set these variables in GitHub → Settings → Environments → $ENV_NAME:"
  for k in "${!VARS[@]}"; do [[ -n "${VARS[$k]}" ]] && printf '      %-28s %s\n' "$k" "${VARS[$k]}"; done
fi

# ----------------------------------------------------------------------------- summary
cat <<EOF

Done.

  Gateway address:   $GATEWAY_URL
  Default hostname:  https://$HOST

Next steps:
  1. In Entra → App registrations → '$GATEWAY_APP' → Authentication → Add a platform → Web,
     add these redirect URIs:
       $GATEWAY_URL/admin/callback
       $GATEWAY_URL/auth/entra/callback
EOF
if [[ "$ENV_NAME" == "staging" ]]; then
  echo "  2. GitHub → Actions → Deploy → Run workflow (branch main). It deploys the app to staging."
else
  echo "  2. Check GitHub → Settings → Environments → production: deployment tag rule 'v*'."
  echo "  3. Release: git tag vX.Y.Z && git push origin vX.Y.Z"
fi
echo "  Then open $GATEWAY_URL/admin and sign in with an account that has the role Gateway.Admin."
