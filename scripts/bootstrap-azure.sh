#!/usr/bin/env bash
# Eenmalige inrichting van één omgeving (staging of production).
# Draai in Azure Cloud Shell (bash) of lokaal met az CLI (en optioneel gh CLI).
#
#   ./scripts/bootstrap-azure.sh staging    <github-owner>/<repo> [westeurope]
#   ./scripts/bootstrap-azure.sh production <github-owner>/<repo> [westeurope]
#
# Doet:
#   1. resourcegroep aanmaken
#   2. Entra-app voor GitHub Actions met OIDC (geen wachtwoorden in GitHub)
#   3. rechten op de resourcegroep
#   4. infrastructuur zonder app uitrollen (Key Vault, opslag, Container Apps-omgeving)
#   5. geheimen in Key Vault zetten (alleen als ze nog niet bestaan)
#   6. GitHub-environment en -variabelen instellen (als gh is ingelogd), anders tonen
# Het script kan veilig opnieuw worden gedraaid.
set -euo pipefail

ENV_NAME="${1:?Gebruik: $0 <staging|production> <owner/repo> [locatie]}"
REPO="${2:?Gebruik: $0 <staging|production> <owner/repo> [locatie]}"
LOCATION="${3:-westeurope}"
[[ "$ENV_NAME" == "staging" || "$ENV_NAME" == "production" ]] || { echo "Omgeving moet staging of production zijn"; exit 1; }

cd "$(dirname "$0")/.."
RG="rg-mcp-gateway-${ENV_NAME}"
SUB_ID=$(az account show --query id -o tsv)
TENANT_ID=$(az account show --query tenantId -o tsv)
echo "Abonnement: $(az account show --query name -o tsv) ($SUB_ID)"
read -r -p "Doorgaan met omgeving '$ENV_NAME' in $RG ($LOCATION)? [j/N] " ok
[[ "$ok" =~ ^[jJyY]$ ]] || exit 1

echo "==> 1. Resourcegroep"
az group create -n "$RG" -l "$LOCATION" --tags app=mcp-gateway environment="$ENV_NAME" -o none
RG_ID=$(az group show -n "$RG" --query id -o tsv)

echo "==> 2. Deploy-identiteit voor GitHub Actions"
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

echo "==> 3. Rechten op $RG (Contributor + RBAC-beheer voor de rol-toewijzingen in Bicep)"
for role in "Contributor" "Role Based Access Control Administrator"; do
  az role assignment create --assignee-object-id "$SP_ID" --assignee-principal-type ServicePrincipal \
    --role "$role" --scope "$RG_ID" -o none 2>/dev/null || true
done

echo "==> 4. Infrastructuur zonder app"
KV=$(IMAGE_TAG="" az deployment group create -g "$RG" -n "bootstrap-$(date +%s)" \
  --template-file infra/main.bicep --parameters "infra/${ENV_NAME}.bicepparam" \
  --query properties.outputs.keyVaultName.value -o tsv)
KV_ID=$(az keyvault show -n "$KV" --query id -o tsv)
ME=$(az ad signed-in-user show --query id -o tsv)
az role assignment create --assignee-object-id "$ME" --assignee-principal-type User \
  --role "Key Vault Secrets Officer" --scope "$KV_ID" -o none 2>/dev/null || true

echo "==> 5. Geheimen in $KV"
kv_has() { az keyvault secret show --vault-name "$KV" -n "$1" --query id -o tsv >/dev/null 2>&1; }
kv_set() {
  for i in $(seq 1 12); do
    az keyvault secret set --vault-name "$KV" -n "$1" --value "$2" -o none 2>/dev/null && return 0
    echo "   wachten op Key Vault-rechten ($i/12)…"; sleep 10
  done
  echo "Kon $1 niet opslaan"; exit 1
}
fernet_key() { openssl rand -base64 32 | tr '+/' '-_'; }

kv_has token-encryption-key || kv_set token-encryption-key "$(fernet_key)"
kv_has session-secret       || kv_set session-secret "$(openssl rand -base64 48 | tr -d '\n')"
if ! kv_has entra-client-secret; then
  read -r -s -p "Client secret van app-registratie 'MCP Gateway' ($ENV_NAME): " v; echo
  kv_set entra-client-secret "$v"
fi
GHCR_USER=""
read -r -p "Is de image in ghcr.io privé? [J/n] " priv
if [[ ! "$priv" =~ ^[nN]$ ]]; then
  read -r -p "GitHub-gebruikersnaam voor het ophalen van de image: " GHCR_USER
  if ! kv_has ghcr-pull-token; then
    read -r -s -p "Classic PAT van $GHCR_USER met alleen 'read:packages': " v; echo
    kv_set ghcr-pull-token "$v"
  fi
fi
echo "   Let op: wijzig TOKEN_ENCRYPTION_KEY nooit zonder migratie; opgeslagen API-gegevens worden dan onleesbaar."

echo "==> 6. GitHub-environment '$ENV_NAME'"
declare -A VARS=(
  [AZURE_CLIENT_ID]="$APP_ID" [AZURE_TENANT_ID]="$TENANT_ID"
  [AZURE_SUBSCRIPTION_ID]="$SUB_ID" [AZURE_RESOURCE_GROUP]="$RG"
  [GHCR_PULL_USERNAME]="$GHCR_USER"
)
if command -v gh >/dev/null && gh auth status >/dev/null 2>&1; then
  gh api -X PUT "repos/${REPO}/environments/${ENV_NAME}" >/dev/null
  for k in "${!VARS[@]}"; do gh variable set "$k" --env "$ENV_NAME" --repo "$REPO" --body "${VARS[$k]}"; done
  echo "   Variabelen gezet. Stel voor 'production' nog 'Required reviewers' in (Settings → Environments)."
else
  echo "   gh CLI niet ingelogd. Zet in GitHub → Settings → Environments → $ENV_NAME deze variabelen:"
  for k in "${!VARS[@]}"; do printf '     %-24s %s\n' "$k" "${VARS[$k]}"; done
fi

echo
echo "Klaar. Key Vault: $KV"
echo "Volgende stap: push naar main (staging) of tag vX.Y.Z (productie)."
