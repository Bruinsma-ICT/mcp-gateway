# Werkwijze

## Wijziging doorvoeren

```bash
git switch -c feature/n-able-toevoegen
# … wijzigen …
pytest && ruff check .
git push -u origin feature/n-able-toevoegen      # maak een pull request
```

1. De pull request draait CI: lint, tests, Bicep-validatie en een testbuild van de image.
2. Na de merge naar `main` gaat de wijziging automatisch naar **staging**.
3. Controleer op staging: `/health`, het beheerportaal, en een Copilot-verzoek met de staging-agent.
4. Release naar **productie**:
   ```bash
   git switch main && git pull
   git tag v1.3.0 -m "N-able toegevoegd"
   git push origin v1.3.0
   ```
   Keur de uitrol goed in *Actions*. Productie krijgt dezelfde image als staging.

Houd wijzigingen bij in [CHANGELOG.md](../CHANGELOG.md).

## Terugdraaien

**Snel, via GitHub**: open in *Actions* de uitrol van de vorige release (bijvoorbeeld `v1.2.0`) en kies **Re-run all jobs**. Die rolt de oude image en de bijbehorende infrastructuur opnieuw uit.

**Noodgeval, direct in Azure**: zet de oude image terug. De eerstvolgende uitrol via GitHub overschrijft dit weer.

```bash
az containerapp update -g rg-mcp-gateway-production -n mcpgw-prd \
  --image ghcr.io/<owner>/mcp-gateway:v1.2.0
```

**Netjes, via GitHub**: revert de commit op `main`, test op staging en tag een nieuwe patchversie, bijvoorbeeld `v1.3.1`.

## Logs bekijken

```bash
az containerapp logs show -g rg-mcp-gateway-staging -n mcpgw-stg --follow
```

Of gebruik Log Analytics (`log-mcpgw-stg`) → `ContainerAppConsoleLogs_CL`. Per verzoek zie je de medewerker, de dienst en de statuscode, maar geen inhoud of API-gegevens.

## Commandline in de container

Via *Container App → Console* in de portal:

```bash
python -m mcpgw.cli list      # medewerkers en gekoppelde diensten
```

## Afhankelijkheden

Dependabot maakt wekelijks pull requests voor Python-pakketten, en maandelijks voor Actions en de base image. Merge ze, controleer staging en neem ze mee in de volgende release.
