# Changelog

## [Unreleased]

## [2.0.0]
### Toegevoegd
- Beheerportaal (`/admin`): per medewerker API-gegevens per dienst koppelen, testen en ontkoppelen, plus een auditlog.
- Generieke credential-injectie via headers of queryparameters, ingesteld in `config/config.yaml`.
- Diensten Autotask, IT Glue en Datto RMM.
- GitHub Actions: CI, uitrol naar staging bij `main`, naar productie bij tag `v*`.
- Infrastructuur als code (Bicep) en een bootstrap-script per omgeving.

## [1.0.0]
- Eerste versie: OAuth-proxy richting de MCP-servers van leveranciers.
