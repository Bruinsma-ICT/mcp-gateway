using 'main.bicep'

// Non-secret settings for PRODUCTION. Secrets are stored in Key Vault (see docs/deployment.md).
// The pipeline sets imageRepository and imageTag.

// Name for all resources (e.g. 'contosogw'). Do not change this after the first deployment.
param namePrefix = 'mcpgw'
param environmentName = 'production'
param imageRepository = readEnvironmentVariable('IMAGE_REPOSITORY', 'ghcr.io/OWNER/mcp-gateway')
param imageTag = readEnvironmentVariable('IMAGE_TAG', '')
param ghcrUsername = readEnvironmentVariable('GHCR_USERNAME', '')

param entraTenantId = '00000000-0000-0000-0000-000000000000' // FILL IN
param entraClientId = '00000000-0000-0000-0000-000000000000' // FILL IN: app registration "MCP Gateway"

// Non-secret settings for the app: MCP server URLs and branding.
// The names must match the ${VAR}s in config/config.yaml. See docs/whitelabel.md.
param appSettings = {
  AUTOTASK_MCP_URL: 'https://mcp19.autotask.net/mcp'
  ITGLUE_MCP_URL: 'https://FILL-IN/mcp'
  DATTO_RMM_MCP_URL: 'https://FILL-IN/mcp'

  BRAND_PRODUCT_NAME: 'MCP Gateway'
  BRAND_ORGANIZATION: ''          // e.g. 'Contoso'
  BRAND_LOGO_URL: ''              // e.g. 'https://www.contoso.com/logo.svg'
  BRAND_ACCENT_COLOR: '#1f5fbf'
  BRAND_EMAIL_PLACEHOLDER: 'name@organization.com'
  BRAND_SUPPORT_TEXT: ''
  BRAND_SUPPORT_URL: ''
  BRAND_PRIMARY_COLOR: ''         // e.g. '#00395F'; empty = accent color
  BRAND_SURFACE_COLOR: ''         // light tiles and rows in reports
  BRAND_FONT_FAMILY: ''           // e.g. "'Segoe UI', sans-serif"

  REPORTS_PRINT_LABEL: ''         // e.g. 'Opslaan als PDF'
  REPORTS_AVAILABLE_LABEL: ''     // e.g. 'Beschikbaar tot {date}'
  REPORTS_LANGUAGE: ''            // e.g. 'nl'
  REPORTS_FOOTER: ''              // e.g. 'Vertrouwelijk. Samengesteld door {product} op {date}.'
}

// Optional: custom services without building your own image. Empty = config/config.yaml from the image.
// param gatewayConfigYaml = loadTextContent('../config/config.yaml')

param customDomain = ''              // e.g. 'mcp-gateway.contoso.com' (see docs/deployment.md)
param customDomainCertificateId = '' // resource ID of the managed certificate

param keyVaultAdminObjectIds = [] // FILL IN
param logLevel = 'INFO'
