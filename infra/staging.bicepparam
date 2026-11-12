using 'main.bicep'

// Niet-geheime instellingen voor STAGING. Geheimen staan in Key Vault (zie docs/uitrol.md).
// imageRepository en imageTag zet de pipeline.

param environmentName = 'staging'
param imageRepository = readEnvironmentVariable('IMAGE_REPOSITORY', 'ghcr.io/OWNER/mcp-gateway')
param imageTag = readEnvironmentVariable('IMAGE_TAG', '')
param ghcrUsername = readEnvironmentVariable('GHCR_USERNAME', '')

param entraTenantId = '00000000-0000-0000-0000-000000000000' // VUL IN
param entraClientId = '00000000-0000-0000-0000-000000000000' // VUL IN: app-registratie "MCP Gateway (staging)"

param itglueMcpUrl = 'https://VUL-IN/mcp'
param dattoRmmMcpUrl = 'https://VUL-IN/mcp'

param customDomain = ''              // bv. 'mcp-gateway.bruinsmakantoor.nl' (zie docs/uitrol.md)
param customDomainCertificateId = '' // resource-ID van het managed certificaat

param keyVaultAdminObjectIds = [] // VUL IN: object-ID van groep "MCP Gateway beheerders"
param logLevel = 'DEBUG'
