# Development workflow

## Making a change

```bash
git switch -c feature/add-n-able
# … make changes …
pytest && ruff check .
git push -u origin feature/add-n-able      # open a pull request
```

1. The pull request runs CI: lint, tests, Bicep validation and a test build of the image.
2. After the merge to `main`, the change goes to **staging** automatically.
3. Check staging: `/health`, the admin portal, and a Copilot request with the staging agent.
4. Release to **production**:
   ```bash
   git switch main && git pull
   git tag v1.3.0 -m "Add N-able"
   git push origin v1.3.0
   ```
   Approve the deployment in *Actions*. Production gets the same image as staging.

Record changes in [CHANGELOG.md](../CHANGELOG.md).

## Rolling back

**Fast, through GitHub**: in *Actions*, open the *Deploy* run of the previous release (for example `v1.2.0`) and choose **Re-run all jobs**. This deploys the old image and its matching infrastructure again.

**Emergency, directly in Azure**: set the old image back. The next deployment through GitHub overwrites this again.

```bash
az containerapp update -g rg-mcp-gateway-production -n mcpgw-prd \
  --image ghcr.io/<owner>/mcp-gateway:v1.2.0
```

**Clean, through GitHub**: revert the commit on `main`, test on staging and tag a new patch version, for example `v1.3.1`.

## Viewing logs

```bash
az containerapp logs show -g rg-mcp-gateway-staging -n mcpgw-stg --follow
```

Or use Log Analytics (`log-mcpgw-stg`) → `ContainerAppConsoleLogs_CL`. For each request you see the user, the service and the status code, but no content or API credentials.

## Command line in the container

Through *Container App → Console* in the Azure portal:

```bash
python -m mcpgw.cli list      # users and linked services
```

## Dependencies

Dependabot opens pull requests weekly for Python packages, and monthly for Actions and the base image. Merge them, check staging and include them in the next release.
