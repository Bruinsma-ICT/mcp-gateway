using 'main.bicep'

// Non-secret settings for STAGING. Secrets are stored in Key Vault (see docs/deployment.md).
// The pipeline sets imageRepository and imageTag.

// Name for all resources (e.g. 'contosogw'). Do not change this after the first deployment.
param namePrefix = 'mcpgw'
param environmentName = 'staging'
param imageRepository = readEnvironmentVariable('IMAGE_REPOSITORY', 'ghcr.io/OWNER/mcp-gateway')
param imageTag = readEnvironmentVariable('IMAGE_TAG', '')
param ghcrUsername = readEnvironmentVariable('GHCR_USERNAME', '')

param entraTenantId = 'f243f109-57d8-4dc2-8241-c69b151fa823'
param entraClientId = '0590c55b-be24-429d-a387-e413887143d9' // app registration "MCP Gateway (staging)"

// Non-secret settings for the app: MCP server URLs and branding.
// The names must match the ${VAR}s in config/config.yaml. See docs/whitelabel.md.
param appSettings = {
  AUTOTASK_MCP_URL: 'https://mcp19.autotask.net/mcp'
  ITGLUE_MCP_URL: 'https://mcp.eu.itglue.com/mcp'
  DATTO_RMM_MCP_URL: 'https://mcp.merlot.rmm.datto.com/mcp'  // platform 2 = Merlot

  BRAND_PRODUCT_NAME: 'MCP Gateway'
  BRAND_ORGANIZATION: ''          // e.g. 'Contoso'
  BRAND_LOGO_URL: ''              // e.g. 'https://www.contoso.com/logo.svg'
  BRAND_ACCENT_COLOR: '#1f5fbf'
  BRAND_EMAIL_PLACEHOLDER: 'name@organization.com'
  BRAND_SUPPORT_TEXT: ''
  BRAND_SUPPORT_URL: ''
}

// Optional: custom services without building your own image. Empty = config/config.yaml from the image.
// param gatewayConfigYaml = loadTextContent('../config/config.yaml')

param customDomain = ''              // e.g. 'mcp-gateway.contoso.com' (see docs/deployment.md)
param customDomainCertificateId = '' // resource ID of the managed certificate

param keyVaultAdminObjectIds = ['4c461dd0-193a-4975-bdbc-f881b2049960'] // "MCP Gateway admins" group
param logLevel = 'DEBUG'
