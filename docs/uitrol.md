# Eerste inrichting

Doorloop deze stappen eerst voor **staging**. Is staging goed, herhaal ze dan voor **productie**. Elke omgeving krijgt een eigen resourcegroep, Key Vault en app-registraties. Een test op staging raakt zo nooit productiegegevens.

## 1. GitHub-repository

1. Maak een **privé** repository aan, bijvoorbeeld `bruinsma/mcp-gateway`, en push deze code:
   ```bash
   git remote add origin https://github.com/<owner>/mcp-gateway.git
   git push -u origin main
   ```
   De eerste push start de uitrol al. Die faalt tot stap 4 klaar is; dat is normaal.
2. **Settings → Branches**: zet branch protection op `main`. Vereis een pull request en vereis dat de checks *Lint en tests*, *Bicep valideren* en *Image bouwen* slagen.
3. **Settings → Environments**: maak `staging` en `production` aan. Zet bij `production` **Required reviewers** aan (bijvoorbeeld jijzelf en een collega) en beperk *Deployment branches and tags* tot tags `v*`.

## 2. Entra ID: app-registraties (per omgeving)

Maak de registraties voor elke omgeving apart aan, bijvoorbeeld *MCP Gateway (staging)* en *MCP Gateway*.

**A. MCP Gateway**

| Instelling | Waarde |
|---|---|
| Expose an API → Application ID URI | `api://<client-id>` |
| Scope | `mcp.access` (Admins and users) |
| App roles | `Gateway.Admin` (Users/Groups) |
| Authentication → Web redirect URI's | `https://<gateway>/admin/callback` en `https://<gateway>/auth/entra/callback` |
| Certificates & secrets | client secret, die vraagt het bootstrap-script |
| API permissions | Microsoft Graph → **Application** → `User.Read.All` → *Grant admin consent* |
| Enterprise app | *Assignment required* = Ja. Wijs de medewerkers toe, en beheerders met de rol `Gateway.Admin` |

Het adres van de gateway (`<gateway>`) ken je pas na de eerste uitrol: `https://mcpgw-stg.<…>.westeurope.azurecontainerapps.io`. Je kunt ook eerst een eigen domein kiezen (zie stap 6).

**B. Copilot MCP Client**: client secret, API permission *MCP Gateway → mcp.access* met admin consent. De redirect-URI volgt in stap 5.

Vul in `infra/<omgeving>.bicepparam` de `entraTenantId`, `entraClientId` (van app A) en de MCP-adressen van IT Glue en Datto RMM in. Voor `keyVaultAdminObjectIds` vul je de object-ID van de beheerdersgroep in. Commit dit; er staan geen geheimen in.

## 3. Azure en GitHub koppelen (script)

Draai dit in **Azure Cloud Shell (bash)** of lokaal met `az` (en eventueel `gh`). Gebruik een account met *Owner* op het abonnement:

```bash
git clone https://github.com/<owner>/mcp-gateway.git && cd mcp-gateway
./scripts/bootstrap-azure.sh staging <owner>/mcp-gateway westeurope
```

Het script:
- maakt `rg-mcp-gateway-staging` aan;
- maakt een deploy-identiteit voor GitHub met OIDC (alleen voor environment `staging`) en geeft die rechten op die resourcegroep;
- rolt de infrastructuur zonder app uit (Key Vault, opslag, Container Apps-omgeving);
- zet de geheimen in Key Vault: de versleutelings- en sessiesleutel worden automatisch gemaakt, het Entra client secret en de GHCR-token worden gevraagd;
- zet de GitHub-variabelen. Is `gh` niet ingelogd, dan toont het script ze, zodat je ze zelf invult onder *Settings → Environments → staging*.

**GHCR-token**: de image staat in de privé GitHub Container Registry. Azure heeft een *classic* Personal Access Token nodig met **alleen** `read:packages`, het liefst van een apart service-account. Maak je het package openbaar, dan is geen token nodig. Kies bij het script dan "n". De image bevat geen geheimen.

## 4. Eerste uitrol

Ga in GitHub naar *Actions → Uitrol → Run workflow* op `main`, of push een commit. De pipeline:
1. draait lint, tests, Bicep-validatie en een testbuild van de image;
2. bouwt en pusht `ghcr.io/<owner>/mcp-gateway:sha-<commit>`;
3. rolt uit naar staging en wacht tot `/health` de nieuwe versie meldt.

Het adres staat in de samenvatting van de workflow-run. Vul het in bij de redirect-URI's van app A (stap 2).

## 5. Copilot Studio (per omgeving een eigen agent)

1. Agent → **Tools → Add a tool → New tool → Model Context Protocol**.
2. Server URL: `https://<gateway>/mcp/autotask`, `/mcp/itglue` en `/mcp/datto-rmm`.
3. **OAuth 2.0 → Manual**:
   - Client ID en secret: app B
   - Authorization URL: `https://login.microsoftonline.com/<tenant>/oauth2/v2.0/authorize`
   - Token en Refresh URL: `https://login.microsoftonline.com/<tenant>/oauth2/v2.0/token`
   - Scopes: `api://<client-id-A>/mcp.access offline_access`
4. Zet de redirect-URL die Copilot Studio toont bij app B.

> De menu's van Copilot Studio veranderen regelmatig. Zoek op "MCP" als de namen afwijken.

## 6. Eigen domein (optioneel)

```bash
RG=rg-mcp-gateway-staging; APP=mcpgw-stg; DOMAIN=mcp-gateway-staging.bruinsmakantoor.nl
az containerapp show -g $RG -n $APP --query properties.customDomainVerificationId -o tsv
# DNS: CNAME  $DOMAIN -> <defaultHostname>   en   TXT asuid.$DOMAIN -> <verificationId>
az containerapp hostname add  -g $RG -n $APP --hostname $DOMAIN
az containerapp hostname bind -g $RG -n $APP --hostname $DOMAIN --environment cae-$APP --validation-method CNAME
az containerapp env certificate list -g $RG -n cae-$APP --query "[].id" -o tsv
```

Zet daarna `customDomain` en `customDomainCertificateId` in de bicepparam en commit. Doe je dit niet, dan haalt de volgende uitrol de domeinkoppeling weer weg. Pas ook de redirect-URI's in Entra aan.

## 7. Productie

Herhaal stap 2 tot en met 6 voor `production`:

```bash
./scripts/bootstrap-azure.sh production <owner>/mcp-gateway westeurope
```

Een release maak je zo:

```bash
git tag v1.0.0 && git push origin v1.0.0
```

Na goedkeuring in GitHub gaat dezelfde image naar productie.

## Belangrijk

- **`token-encryption-key` nooit wijzigen of verwijderen.** Zonder die sleutel zijn de opgeslagen API-gegevens onleesbaar. Key Vault van productie heeft daarom purge protection.
- **Back-up**: de file share `gateway-data` heeft soft delete van 14 dagen. Zet voor productie eventueel ook *Azure Backup for Files* aan.
- **Precies één replica**: SQLite ondersteunt één instantie. Tijdens een uitrol draaien heel even twee revisies naast elkaar. Bij dit gebruik is dat geen probleem.
