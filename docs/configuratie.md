# Diensten configureren

Alle diensten staan in [`config/config.yaml`](../config/config.yaml). Dat bestand is gelijk voor staging en productie. Wat per omgeving verschilt (adressen, Entra-ID's) komt binnen via `${VARIABELE}` uit `infra/<omgeving>.bicepparam`. Geheimen staan nooit in dit bestand.

## Headernamen invullen

Autotask (`https://mcp19.autotask.net/mcp`) verwacht API-gegevens bij elk verzoek. Zonder die gegevens antwoordt de server `username is missing or blank`. De exacte headernamen staan in de connectorinstellingen in Claude. Vervang de regels met `VUL IN` door die namen. Doe hetzelfde voor IT Glue en Datto RMM.

```yaml
autotask:
  display_name: Autotask
  upstream_url: ${AUTOTASK_MCP_URL:-https://mcp19.autotask.net/mcp}
  auth:
    type: credentials
    fields:                                   # velden in het beheerportaal
      - name: username
        label: API-gebruikersnaam
        help: E-mailadres van de API-only resource in Autotask
      - name: secret
        label: Secret
        secret: true                          # wordt nooit teruggetoond
    headers:                                  # wat de gateway meestuurt
      <HeaderNaam>: "{username}"
      <HeaderNaam>: "{secret}"
```

Mogelijkheden in `headers` en `query`:

| Template | Resultaat |
|---|---|
| `"{veld}"` | de waarde van het veld |
| `"Bearer {token}"` | vaste tekst plus de waarde |
| `"Basic {basic:user:secret}"` | Basic-auth, base64 van `user:secret` |
| `"{b64:veld}"` | de waarde in base64 |

Bij het opstarten controleert de gateway dat elke template alleen naar bestaande velden verwijst. De test `test_repository_config_laadt` doet dat ook in CI.

## Een dienst toevoegen

1. Voeg een blok toe onder `services:`. De naam (bijvoorbeeld `n-able`) bepaalt het adres `/mcp/n-able`.
2. Komt het adres per omgeving uit Bicep, voeg dan in `infra/main.bicep` een parameter en een `env`-regel toe, en vul die in beide bicepparam-bestanden in.
3. Maak een pull request. Na de merge staat de dienst op staging en verschijnt hij als kolom in het beheerportaal.
4. Voeg de tool toe aan de Copilot Studio-agent.

## MCP-servers met OAuth

Een dienst die OAuth gebruikt (zoals de MCP's die alleen Claude en ChatGPT toestaan) configureer je zo:

```yaml
andere-dienst:
  upstream_url: https://mcp.example.com/mcp
  auth:
    type: oauth
    oauth: {}        # automatisch ontdekken + Dynamic Client Registration
```

Medewerkers koppelen zo'n dienst zelf via een link in Copilot. Dat lukt alleen als de leverancier de redirect-URI `https://<gateway>/oauth/callback` accepteert. Lukt dat niet, vraag de leverancier dan om een vaste client en vul `oauth.client_id` en `client_secret` in.
