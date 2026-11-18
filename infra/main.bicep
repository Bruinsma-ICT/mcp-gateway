// MCP gateway on Azure Container Apps — one resource group per environment (staging / production).
targetScope = 'resourceGroup'

@allowed(['staging', 'production'])
param environmentName string

param location string = resourceGroup().location

@description('Short name for all resources (lowercase letters/digits, max. 10 characters), e.g. mcpgw or contosogw.')
@minLength(2)
@maxLength(10)
param namePrefix string = 'mcpgw'

@description('Full image name without tag, e.g. ghcr.io/<owner>/mcp-gateway')
param imageRepository string

@description('Image tag (commit SHA or version). Empty = infrastructure only, no app.')
param imageTag string = ''

@description('GitHub user for pulling a private image from ghcr.io. Empty = public image.')
param ghcrUsername string = ''

@description('Public URL of the gateway, without a trailing /. Empty = default Container Apps URL.')
param publicBaseUrl string = ''

param entraTenantId string
param entraClientId string

@description('Additional environment variables for the app (non-secret): MCP URLs, BRAND_* branding, etc. See docs/whitelabel.md.')
param appSettings object = {}

@description('Full gateway configuration (YAML) that replaces the config in the image. Empty = config/config.yaml from the image.')
@secure()
param gatewayConfigYaml string = ''

@description('Object IDs (users/groups) allowed to manage secrets in Key Vault, comma-separated.')
param keyVaultAdminObjectIds string = ''

param logLevel string = 'INFO'

@description('Custom domain, e.g. mcp-gateway.contoso.com. Empty = none. See docs/deployment.md.')
param customDomain string = ''

@description('Resource ID of the (managed) certificate for customDomain.')
param customDomainCertificateId string = ''

var short = environmentName == 'production' ? 'prd' : 'stg'
var suffix = take(uniqueString(resourceGroup().id), 6)
var appName = '${toLower(namePrefix)}-${short}'
var deployApp = !empty(imageTag)
var tags = { app: 'mcp-gateway', environment: environmentName }
// Bicep sets these names itself; appSettings cannot override them.
var reservedEnv = [
  'APP_VERSION'
  'LOG_LEVEL'
  'PUBLIC_BASE_URL'
  'ENTRA_TENANT_ID'
  'ENTRA_CLIENT_ID'
  'ENTRA_CLIENT_SECRET'
  'TOKEN_ENCRYPTION_KEY'
  'SESSION_SECRET'
  'MCPGW_CONFIG_YAML'
]
// Empty settings are left out, so the app falls back to the defaults in config/config.yaml.
var customEnv = filter(map(items(appSettings), s => { name: s.key, value: string(s.value) }), e => !empty(e.value))
var kvAdminIds = filter(map(split(keyVaultAdminObjectIds, ','), id => trim(id)), id => !empty(id))

// Built-in roles
var kvSecretsUser = '4633458b-17de-408a-b874-0445c86b69e6'
var kvSecretsOfficer = 'b86a8fe4-44ce-4948-aee5-eccb2c155cd7'

resource logs 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: 'log-${appName}'
  location: location
  tags: tags
  properties: {
    sku: { name: 'PerGB2018' }
    retentionInDays: 30
  }
}

resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: 'id-${appName}'
  location: location
  tags: tags
}

resource kv 'Microsoft.KeyVault/vaults@2023-07-01' = {
  name: 'kv-${appName}-${suffix}'
  location: location
  tags: tags
  properties: {
    tenantId: subscription().tenantId
    sku: { family: 'A', name: 'standard' }
    enableRbacAuthorization: true
    enableSoftDelete: true
    softDeleteRetentionInDays: 90
    enablePurgeProtection: environmentName == 'production' ? true : null
  }
}

resource kvAppAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(kv.id, identity.id, kvSecretsUser)
  scope: kv
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', kvSecretsUser)
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
  }
}

resource kvAdmins 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for oid in kvAdminIds: {
  name: guid(kv.id, oid, kvSecretsOfficer)
  scope: kv
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', kvSecretsOfficer)
    principalId: oid
  }
}]

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: take('st${replace(toLower(namePrefix), '-', '')}${short}${uniqueString(resourceGroup().id)}', 24)
  location: location
  tags: tags
  sku: { name: environmentName == 'production' ? 'Standard_ZRS' : 'Standard_LRS' }
  kind: 'StorageV2'
  properties: {
    minimumTlsVersion: 'TLS1_2'
    allowBlobPublicAccess: false
    supportsHttpsTrafficOnly: true
    allowSharedKeyAccess: true // required for the Azure Files mount in Container Apps
  }
}

resource fileService 'Microsoft.Storage/storageAccounts/fileServices@2023-05-01' = {
  parent: storage
  name: 'default'
  properties: {
    shareDeleteRetentionPolicy: { enabled: true, days: 14 }
  }
}

resource share 'Microsoft.Storage/storageAccounts/fileServices/shares@2023-05-01' = {
  parent: fileService
  name: 'gateway-data'
  properties: { shareQuota: 1 }
}

resource env 'Microsoft.App/managedEnvironments@2024-03-01' = {
  name: 'cae-${appName}'
  location: location
  tags: tags
  properties: {
    appLogsConfiguration: {
      destination: 'log-analytics'
      logAnalyticsConfiguration: {
        customerId: logs.properties.customerId
        sharedKey: logs.listKeys().primarySharedKey
      }
    }
  }
}

resource envStorage 'Microsoft.App/managedEnvironments/storages@2024-03-01' = {
  parent: env
  name: 'data'
  properties: {
    azureFile: {
      accountName: storage.name
      accountKey: storage.listKeys().keys[0].value
      shareName: share.name
      accessMode: 'ReadWrite'
    }
  }
}

var baseUrl = !empty(publicBaseUrl) ? publicBaseUrl : (!empty(customDomain) ? 'https://${customDomain}' : 'https://${appName}.${env.properties.defaultDomain}')

var kvSecrets = [
  { name: 'entra-client-secret', keyVaultUrl: '${kv.properties.vaultUri}secrets/entra-client-secret', identity: identity.id }
  { name: 'token-encryption-key', keyVaultUrl: '${kv.properties.vaultUri}secrets/token-encryption-key', identity: identity.id }
  { name: 'session-secret', keyVaultUrl: '${kv.properties.vaultUri}secrets/session-secret', identity: identity.id }
]
var configSecret = [
  { name: 'gateway-config', value: gatewayConfigYaml }
]
var ghcrSecret = [
  { name: 'ghcr-token', keyVaultUrl: '${kv.properties.vaultUri}secrets/ghcr-pull-token', identity: identity.id }
]

resource app 'Microsoft.App/containerApps@2024-03-01' = if (deployApp) {
  name: appName
  location: location
  tags: tags
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${identity.id}': {} }
  }
  dependsOn: [kvAppAccess]
  properties: {
    managedEnvironmentId: env.id
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: {
        external: true
        targetPort: 8080
        transport: 'auto'
        allowInsecure: false
        // If the domain is not in Bicep, every deployment removes the binding again.
        customDomains: empty(customDomain) ? [] : [
          {
            name: customDomain
            certificateId: empty(customDomainCertificateId) ? null : customDomainCertificateId
            bindingType: empty(customDomainCertificateId) ? 'Disabled' : 'SniEnabled'
          }
        ]
      }
      secrets: concat(kvSecrets, empty(gatewayConfigYaml) ? [] : configSecret, empty(ghcrUsername) ? [] : ghcrSecret)
      registries: empty(ghcrUsername) ? [] : [
        { server: 'ghcr.io', username: ghcrUsername, passwordSecretRef: 'ghcr-token' }
      ]
    }
    template: {
      containers: [
        {
          name: 'gateway'
          image: '${imageRepository}:${imageTag}'
          resources: { cpu: json('0.5'), memory: '1Gi' }
          env: concat([
            { name: 'APP_VERSION', value: imageTag }
            { name: 'LOG_LEVEL', value: logLevel }
            { name: 'PUBLIC_BASE_URL', value: baseUrl }
            { name: 'ENTRA_TENANT_ID', value: entraTenantId }
            { name: 'ENTRA_CLIENT_ID', value: entraClientId }
            { name: 'ENTRA_CLIENT_SECRET', secretRef: 'entra-client-secret' }
            { name: 'TOKEN_ENCRYPTION_KEY', secretRef: 'token-encryption-key' }
            { name: 'SESSION_SECRET', secretRef: 'session-secret' }
          ], empty(gatewayConfigYaml) ? [] : [
            { name: 'MCPGW_CONFIG_YAML', secretRef: 'gateway-config' }
          ], filter(customEnv, e => !contains(reservedEnv, e.name)))
          volumeMounts: [{ volumeName: 'data', mountPath: '/data' }]
          probes: [
            { type: 'Liveness', httpGet: { path: '/health', port: 8080 }, periodSeconds: 30 }
            { type: 'Readiness', httpGet: { path: '/health', port: 8080 }, periodSeconds: 10 }
          ]
        }
      ]
      volumes: [
        {
          name: 'data'
          storageType: 'AzureFile'
          storageName: envStorage.name
          // uid/gid = user in the container; nobrl prevents SQLite locking issues on SMB
          mountOptions: 'uid=10001,gid=10001,dir_mode=0700,file_mode=0600,nobrl'
        }
      ]
      // SQLite: exactly one instance
      scale: { minReplicas: 1, maxReplicas: 1 }
    }
  }
}

output keyVaultName string = kv.name
output environmentName string = env.name
output customDomainVerificationId string = deployApp ? app.properties.customDomainVerificationId : ''
output appUrl string = baseUrl
output defaultHostname string = '${appName}.${env.properties.defaultDomain}'
