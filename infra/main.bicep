// MCP-gateway op Azure Container Apps — één resourcegroep per omgeving (staging / production).
targetScope = 'resourceGroup'

@allowed(['staging', 'production'])
param environmentName string

param location string = resourceGroup().location

@description('Volledige image zonder tag, bv. ghcr.io/bruinsma/mcp-gateway')
param imageRepository string

@description('Image-tag (commit-SHA of versie). Leeg = alleen infrastructuur, geen app.')
param imageTag string = ''

@description('GitHub-gebruiker voor het ophalen van een privé image uit ghcr.io. Leeg = publieke image.')
param ghcrUsername string = ''

@description('Extern adres van de gateway, zonder / aan het eind. Leeg = standaard Container Apps-adres.')
param publicBaseUrl string = ''

param entraTenantId string
param entraClientId string

param autotaskMcpUrl string = 'https://mcp19.autotask.net/mcp'
param itglueMcpUrl string
param dattoRmmMcpUrl string

@description('Object-ID\'s (gebruikers/groepen) die geheimen in Key Vault mogen beheren.')
param keyVaultAdminObjectIds array = []

param logLevel string = 'INFO'

@description('Eigen domein, bv. mcp-gateway.bruinsmakantoor.nl. Leeg = geen. Zie docs/uitrol.md.')
param customDomain string = ''

@description('Resource-ID van het (managed) certificaat voor customDomain.')
param customDomainCertificateId string = ''

var short = environmentName == 'production' ? 'prd' : 'stg'
var suffix = take(uniqueString(resourceGroup().id), 6)
var appName = 'mcpgw-${short}'
var deployApp = !empty(imageTag)
var tags = { app: 'mcp-gateway', environment: environmentName }

// Ingebouwde rollen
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

resource kvAdmins 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for oid in keyVaultAdminObjectIds: {
  name: guid(kv.id, oid, kvSecretsOfficer)
  scope: kv
  properties: {
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', kvSecretsOfficer)
    principalId: oid
  }
}]

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: take('stmcpgw${short}${uniqueString(resourceGroup().id)}', 24)
  location: location
  tags: tags
  sku: { name: environmentName == 'production' ? 'Standard_ZRS' : 'Standard_LRS' }
  kind: 'StorageV2'
  properties: {
    minimumTlsVersion: 'TLS1_2'
    allowBlobPublicAccess: false
    supportsHttpsTrafficOnly: true
    allowSharedKeyAccess: true // vereist voor Azure Files-koppeling in Container Apps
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
        // Staat het domein niet in Bicep, dan haalt elke uitrol de koppeling weer weg.
        customDomains: empty(customDomain) ? [] : [
          {
            name: customDomain
            certificateId: empty(customDomainCertificateId) ? null : customDomainCertificateId
            bindingType: empty(customDomainCertificateId) ? 'Disabled' : 'SniEnabled'
          }
        ]
      }
      secrets: empty(ghcrUsername) ? kvSecrets : concat(kvSecrets, ghcrSecret)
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
          env: [
            { name: 'APP_VERSION', value: imageTag }
            { name: 'LOG_LEVEL', value: logLevel }
            { name: 'PUBLIC_BASE_URL', value: baseUrl }
            { name: 'ENTRA_TENANT_ID', value: entraTenantId }
            { name: 'ENTRA_CLIENT_ID', value: entraClientId }
            { name: 'AUTOTASK_MCP_URL', value: autotaskMcpUrl }
            { name: 'ITGLUE_MCP_URL', value: itglueMcpUrl }
            { name: 'DATTO_RMM_MCP_URL', value: dattoRmmMcpUrl }
            { name: 'ENTRA_CLIENT_SECRET', secretRef: 'entra-client-secret' }
            { name: 'TOKEN_ENCRYPTION_KEY', secretRef: 'token-encryption-key' }
            { name: 'SESSION_SECRET', secretRef: 'session-secret' }
          ]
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
          // uid/gid = gebruiker in de container; nobrl voorkomt SQLite-lockproblemen op SMB
          mountOptions: 'uid=10001,gid=10001,dir_mode=0700,file_mode=0600,nobrl'
        }
      ]
      // SQLite: precies één instantie
      scale: { minReplicas: 1, maxReplicas: 1 }
    }
  }
}

output keyVaultName string = kv.name
output environmentName string = env.name
output customDomainVerificationId string = deployApp ? app.properties.customDomainVerificationId : ''
output appUrl string = baseUrl
output defaultHostname string = '${appName}.${env.properties.defaultDomain}'
