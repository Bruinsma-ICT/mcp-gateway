#!/usr/bin/env bash
# One-time setup of a single environment (staging or production).
# Run in Azure Cloud Shell (bash) or locally with the az CLI (and optionally the gh CLI).
#
#   ./scripts/bootstrap-azure.sh staging    <github-owner>/<repo> [westeurope]
#   ./scripts/bootstrap-azure.sh production <github-owner>/<repo> [westeurope]
#
# Optional (whitelabel):  RESOURCE_GROUP=rg-contoso-mcp-staging ./scripts/bootstrap-azure.sh staging ...
#   RESOURCE_GROUP  name of the resource group (default rg-mcp-gateway-<environment>)
#   GATEWAY_APP     name of the gateway's Entra app registration (default "MCP Gateway"), only used in the prompt
#
# Steps:
#   1. create the resource group
#   2. Entra app for GitHub Actions with OIDC (no passwords in GitHub)
#   3. permissions on the resource group
#   4. deploy the infrastructure without the app (Key Vault, storage, Container Apps environment)
#   5. store secrets in Key Vault (only if they do not exist yet)
#   6. set up the GitHub environment and variables (if gh is logged in), otherwise print them
# The script is safe to re-run.
set -euo pipefail

ENV_NAME="${1:?Usage: $0 <staging|production> <owner/repo> [location]}"
REPO="${2:?Usage: $0 <staging|production> <owner/repo> [location]}"
LOCATION="${3:-westeurope}"
[[ "$ENV_NAME" == "staging" || "$ENV_NAME" == "production" ]] || { echo "Environment must be staging or production"; exit 1; }

cd "$(dirname "$0")/.."
RG="${RESOURCE_GROUP:-rg-mcp-gateway-${ENV_NAME}}"
GATEWAY_APP="${GATEWAY_APP:-MCP Gateway}"
SUB_ID=$(az account show --query id -o tsv)
TENANT_ID=$(az account show --query tenantId -o tsv)
echo "Subscription: $(az account show --query name -o tsv) ($SUB_ID)"
read -r -p "Continue with environment '$ENV_NAME' in $RG ($LOCATION)? [y/N] " ok
[[ "$ok" =~ ^[yY]$ ]] || exit 1

echo "==> 1. Resource group"
az group create -n "$RG" -l "$LOCATION" --tags app=mcp-gateway environment="$ENV_NAME" -o none
RG_ID=$(az group show -n "$RG" --query id -o tsv)

echo "==> 2. Deployment identity for GitHub Actions"
APP_NAME="github-${REPO//\//-}-${ENV_NAME}"
APP_ID=$(az ad app list --display-name "$APP_NAME" --query "[0].appId" -o tsv)
if [[ -z "$APP_ID" ]]; then
  APP_ID=$(az ad app create --display-name "$APP_NAME" --query appId -o tsv)
  az ad sp create --id "$APP_ID" -o none
fi
SP_ID=$(az ad sp show --id "$APP_ID" --query id -o tsv)
SUBJECT="repo:${REPO}:environment:${ENV_NAME}"
if ! az ad app federated-credential list --id "$APP_ID" --query "[].subject" -o tsv | grep -qx "$SUBJECT"; then
  az ad app federated-credential create --id "$APP_ID" --parameters "{
    \"name\": \"github-${ENV_NAME}\",
    \"issuer\": \"https://token.actions.githubusercontent.com\",
    \"subject\": \"${SUBJECT}\",
    \"audiences\": [\"api://AzureADTokenExchange\"]
  }" -o none
fi

echo "==> 3. Permissions on $RG (Contributor + RBAC administration for the role assignments in Bicep)"
for role in "Contributor" "Role Based Access Control Administrator"; do
  az role assignment create --assignee-object-id "$SP_ID" --assignee-principal-type ServicePrincipal \
    --role "$role" --scope "$RG_ID" -o none 2>/dev/null || true
done

echo "==> 4. Infrastructure without the app"
KV=$(IMAGE_TAG="" az deployment group create -g "$RG" -n "bootstrap-$(date +%s)" \
  --template-file infra/main.bicep --parameters "infra/${ENV_NAME}.bicepparam" \
  --query properties.outputs.keyVaultName.value -o tsv)
KV_ID=$(az keyvault show -n "$KV" --query id -o tsv)
ME=$(az ad signed-in-user show --query id -o tsv)
az role assignment create --assignee-object-id "$ME" --assignee-principal-type User \
  --role "Key Vault Secrets Officer" --scope "$KV_ID" -o none 2>/dev/null || true

echo "==> 5. Secrets in $KV"
kv_has() { az keyvault secret show --vault-name "$KV" -n "$1" --query id -o tsv >/dev/null 2>&1; }
kv_set() {
  for i in $(seq 1 12); do
    az keyvault secret set --vault-name "$KV" -n "$1" --value "$2" -o none 2>/dev/null && return 0
    echo "   waiting for Key Vault permissions ($i/12)…"; sleep 10
  done
  echo "Could not store $1"; exit 1
}
fernet_key() { openssl rand -base64 32 | tr '+/' '-_'; }

kv_has token-encryption-key || kv_set token-encryption-key "$(fernet_key)"
kv_has session-secret       || kv_set session-secret "$(openssl rand -base64 48 | tr -d '\n')"
if ! kv_has entra-client-secret; then
  read -r -s -p "Client secret of app registration '$GATEWAY_APP' ($ENV_NAME): " v; echo
  kv_set entra-client-secret "$v"
fi
GHCR_USER=""
read -r -p "Is the image in ghcr.io private? [Y/n] " priv
if [[ ! "$priv" =~ ^[nN]$ ]]; then
  read -r -p "GitHub username for pulling the image: " GHCR_USER
  if ! kv_has ghcr-pull-token; then
    read -r -s -p "Classic PAT of $GHCR_USER with only 'read:packages': " v; echo
    kv_set ghcr-pull-token "$v"
  fi
fi
echo "   Note: never change TOKEN_ENCRYPTION_KEY without a migration; stored API credentials would become unreadable."

echo "==> 6. GitHub environment '$ENV_NAME'"
declare -A VARS=(
  [AZURE_CLIENT_ID]="$APP_ID" [AZURE_TENANT_ID]="$TENANT_ID"
  [AZURE_SUBSCRIPTION_ID]="$SUB_ID" [AZURE_RESOURCE_GROUP]="$RG"
  [GHCR_PULL_USERNAME]="$GHCR_USER"
)
if command -v gh >/dev/null && gh auth status >/dev/null 2>&1; then
  gh api -X PUT "repos/${REPO}/environments/${ENV_NAME}" >/dev/null
  for k in "${!VARS[@]}"; do gh variable set "$k" --env "$ENV_NAME" --repo "$REPO" --body "${VARS[$k]}"; done
  echo "   Variables set. For 'production', also configure 'Required reviewers' (Settings → Environments)."
else
  echo "   gh CLI not logged in. Set these variables in GitHub → Settings → Environments → $ENV_NAME:"
  for k in "${!VARS[@]}"; do printf '     %-24s %s\n' "$k" "${VARS[$k]}"; done
fi

echo
echo "Done. Key Vault: $KV"
echo "Next step: push to main (staging) or tag vX.Y.Z (production)."
