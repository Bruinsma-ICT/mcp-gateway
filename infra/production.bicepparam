using 'main.bicep'

// PRODUCTION. This file contains no installation data: every value comes from an environment
// variable. The deploy pipeline fills them from the GitHub variables of the environment
// 'production' (Settings -> Environments -> production -> Variables); scripts/bootstrap-azure.sh and
// scripts/set-settings.sh set those. Empty = default. See docs/deployment.md and infra/settings.example.env.

param environmentName = 'production'
param namePrefix = readEnvironmentVariable('NAME_PREFIX', 'mcpgw') // do not change after the first deployment
param imageRepository = readEnvironmentVariable('IMAGE_REPOSITORY', 'ghcr.io/OWNER/mcp-gateway')
param imageTag = readEnvironmentVariable('IMAGE_TAG', '')
param ghcrUsername = readEnvironmentVariable('GHCR_USERNAME', '')

param entraTenantId = readEnvironmentVariable('ENTRA_TENANT_ID', '')
param entraClientId = readEnvironmentVariable('ENTRA_CLIENT_ID', '')
param keyVaultAdminObjectIds = readEnvironmentVariable('KEYVAULT_ADMIN_OBJECT_IDS', '') // comma-separated
param customDomain = readEnvironmentVariable('CUSTOM_DOMAIN', '')
param customDomainCertificateId = readEnvironmentVariable('CUSTOM_DOMAIN_CERTIFICATE_ID', '')
param logLevel = readEnvironmentVariable('LOG_LEVEL', 'INFO')

// Settings for the app. Empty values are not passed on, so config/config.yaml uses its defaults.
param appSettings = {
  // MCP server URLs (the ${VAR}s in config/config.yaml)
  AUTOTASK_MCP_URL: readEnvironmentVariable('AUTOTASK_MCP_URL', '')
  ITGLUE_MCP_URL: readEnvironmentVariable('ITGLUE_MCP_URL', '')
  DATTO_RMM_MCP_URL: readEnvironmentVariable('DATTO_RMM_MCP_URL', '')

  // Branding (docs/whitelabel.md)
  BRAND_PRODUCT_NAME: readEnvironmentVariable('BRAND_PRODUCT_NAME', '')
  BRAND_ORGANIZATION: readEnvironmentVariable('BRAND_ORGANIZATION', '')
  BRAND_LOGO_URL: readEnvironmentVariable('BRAND_LOGO_URL', '')
  BRAND_ACCENT_COLOR: readEnvironmentVariable('BRAND_ACCENT_COLOR', '')
  BRAND_ACCENT_COLOR_DARK: readEnvironmentVariable('BRAND_ACCENT_COLOR_DARK', '')
  BRAND_PRIMARY_COLOR: readEnvironmentVariable('BRAND_PRIMARY_COLOR', '')
  BRAND_SURFACE_COLOR: readEnvironmentVariable('BRAND_SURFACE_COLOR', '')
  BRAND_FONT_FAMILY: readEnvironmentVariable('BRAND_FONT_FAMILY', '')
  BRAND_FONT_CSS_URL: readEnvironmentVariable('BRAND_FONT_CSS_URL', '')
  BRAND_EMAIL_PLACEHOLDER: readEnvironmentVariable('BRAND_EMAIL_PLACEHOLDER', '')
  BRAND_SUPPORT_TEXT: readEnvironmentVariable('BRAND_SUPPORT_TEXT', '')
  BRAND_SUPPORT_URL: readEnvironmentVariable('BRAND_SUPPORT_URL', '')
  BRAND_TIMEZONE: readEnvironmentVariable('BRAND_TIMEZONE', '')
  BRAND_DATE_FORMAT: readEnvironmentVariable('BRAND_DATE_FORMAT', '')

  // Report pages (docs/configuration.md)
  REPORTS_ENABLED: readEnvironmentVariable('REPORTS_ENABLED', '')
  REPORTS_SERVICE: readEnvironmentVariable('REPORTS_SERVICE', '')
  REPORTS_TTL_HOURS: readEnvironmentVariable('REPORTS_TTL_HOURS', '')
  REPORTS_PRINT_LABEL: readEnvironmentVariable('REPORTS_PRINT_LABEL', '')
  REPORTS_AVAILABLE_LABEL: readEnvironmentVariable('REPORTS_AVAILABLE_LABEL', '')
  REPORTS_LANGUAGE: readEnvironmentVariable('REPORTS_LANGUAGE', '')
  REPORTS_FOOTER: readEnvironmentVariable('REPORTS_FOOTER', '')
}

// Optional: custom services without building your own image. Empty = config/config.yaml from the image.
// param gatewayConfigYaml = loadTextContent('../config/config.yaml')
