# MCP-gateway voor Microsoft Copilot

Met deze gateway kunnen medewerkers van Bruinsma Kantoor & ICT de MCP-servers van **Autotask, IT Glue en Datto RMM** gebruiken in Microsoft Copilot (Copilot Studio, Teams, M365 Copilot). In een beheerportaal koppel je per medewerker de juiste API-gebruiker.

```
Medewerker in Copilot ──(Entra ID)──► MCP-gateway ──(API-gegevens van díe medewerker)──► Autotask / IT Glue / Datto RMM MCP
                                          │
                                          └── /admin  beheerportaal (Entra-login, rol Gateway.Admin)
```

* **Copilot** kent alleen Entra ID. De API-gegevens ziet het nooit.
* **Beheerportaal** (`/admin`): medewerker opzoeken, API-gegevens per dienst invullen, testen, ontkoppelen, en een auditlog.
* **Generiek**: welke velden en headers een dienst gebruikt, staat in [`config/config.yaml`](config/config.yaml). Een nieuwe MCP voeg je toe zonder code aan te passen.
* **Veilig**: API-gegevens worden versleuteld opgeslagen, geheimen staan in Key Vault, GitHub logt in bij Azure via OIDC (geen wachtwoorden) en het portaal is beschermd tegen CSRF.

## Omgevingen

| Omgeving | Wanneer | Image-tag |
|---|---|---|
| **staging** | elke push/merge naar `main` | `sha-<commit>` en `staging` |
| **productie** | git-tag `vX.Y.Z` op een commit die al op staging stond, na goedkeuring | dezelfde image, plus `vX.Y.Z` en `production` |

Productie krijgt dus precies de image die op staging getest is. Er wordt niets opnieuw gebouwd.

## Repository

```
mcpgw/                 applicatie (Starlette)
  templates/           HTML van het beheerportaal
config/config.yaml     diensten, velden en headers (geen geheimen)
infra/                 Bicep: Container Apps, Key Vault, opslag, identiteit
  staging.bicepparam   instellingen per omgeving
  production.bicepparam
scripts/bootstrap-azure.sh   eenmalige inrichting per omgeving
.github/workflows/     CI, image bouwen, uitrollen
tests/                 integratietests met nep-Entra, nep-Graph en nep-leveranciers
docs/                  uitrol, configuratie, werkwijze
```

## Aan de slag

1. **Eerste inrichting** (eenmalig per omgeving): [docs/uitrol.md](docs/uitrol.md)
2. **Headernamen en diensten instellen**: [docs/configuratie.md](docs/configuratie.md)
3. **Dagelijkse werkwijze** (branches, releases, terugdraaien): [docs/werkwijze.md](docs/werkwijze.md)

## Lokaal ontwikkelen

```bash
python -m venv .venv && . .venv/bin/activate       # Windows: .venv\Scripts\activate
pip install -r requirements.txt -r requirements-dev.txt
pytest && ruff check .

cp .env.example .env                                # vul in; sleutels via: python -m mcpgw.cli genkeys
set -a; . ./.env; set +a
uvicorn mcpgw:app_from_env --factory --port 8080 --reload
```
