targetScope = 'resourceGroup'

@description('Object ID of the existing Community Desk system-assigned managed identity. Only the consent container is shared.')
@minLength(36)
@maxLength(36)
param deskPrincipalId string
param name string = 'gmg-mcp-4dbcc4d1'
param location string = 'westus3'
param storageName string = 'gmgmcp4dbcc4d1'
param directoryStorageName string = 'gmgujy3crg6ebuus'
@description('Use the same network snapshot as the Desk. Pass an empty string when disabled.')
param networkSnapshot string

@description('Keep false for scale-to-zero. True reserves one HTTP instance for a short benchmark only.')
param warm bool = false
@description('Kill switch for the MCP application. Set false to deny calls without deleting stored state.')
param enabled bool = true
@minValue(1)
@maxValue(2000)
param dailyLimit int = 2000
@minValue(1)
@maxValue(500)
param memberDailyLimit int = 500
@minValue(1)
@maxValue(10000)
param monthlyLimit int = 10000

var origin = 'https://${name}.azurewebsites.net'

resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: '${name}-worker'
  location: location
}

resource storage 'Microsoft.Storage/storageAccounts@2023-05-01' = {
  name: storageName
  location: location
  kind: 'StorageV2'
  sku: { name: 'Standard_LRS' }
  properties: {
    accessTier: 'Hot'
    allowBlobPublicAccess: false
    allowSharedKeyAccess: false
    defaultToOAuthAuthentication: true
    supportsHttpsTrafficOnly: true
    minimumTlsVersion: 'TLS1_2'
  }
}

resource blobs 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' = {
  parent: storage
  name: 'default'
  properties: {
    deleteRetentionPolicy: { enabled: false }
    isVersioningEnabled: false
  }
}

resource packages 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blobs
  name: 'deployment'
  properties: { publicAccess: 'None' }
}

resource consent 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blobs
  name: 'consent'
  properties: { publicAccess: 'None' }
}

resource tokens 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' = {
  parent: blobs
  name: 'tokens'
  properties: { publicAccess: 'None' }
}

// Lifecycle cleanup is asynchronous. The service enforces credential expiry on every call.
// Neither rule applies to the Functions runtime or deployment packages.
resource retention 'Microsoft.Storage/storageAccounts/managementPolicies@2023-05-01' = {
  parent: storage
  name: 'default'
  properties: {
    policy: {
      rules: [
        {
          name: 'expireConsentRequests'
          enabled: true
          type: 'Lifecycle'
          definition: {
            filters: {
              blobTypes: ['blockBlob']
              prefixMatch: ['consent/requests/']
            }
            actions: {
              baseBlob: {
                delete: { daysAfterModificationGreaterThan: 1 }
              }
            }
          }
        }
        {
          name: 'expireTokenState'
          enabled: true
          type: 'Lifecycle'
          definition: {
            filters: {
              blobTypes: ['blockBlob']
              prefixMatch: ['tokens/']
            }
            actions: {
              baseBlob: {
                delete: { daysAfterModificationGreaterThan: 32 }
              }
            }
          }
        }
      ]
    }
  }
}

resource directoryStorage 'Microsoft.Storage/storageAccounts@2023-05-01' existing = {
  name: directoryStorageName
}
resource directoryBlobs 'Microsoft.Storage/storageAccounts/blobServices@2023-05-01' existing = {
  parent: directoryStorage
  name: 'default'
}
resource directory 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' existing = {
  parent: directoryBlobs
  name: 'gmg-directory'
}

resource hostStorageAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: storage
  name: guid(storage.id, identity.id, 'functions-host-blob-owner')
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'b7e6dc6d-f1e8-4753-8033-0f276bb0955b')
  }
}

resource directoryReader 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: directory
  name: guid(directory.id, identity.id, 'mcp-directory-reader')
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '2a2b9908-6ea1-4ae2-8e65-a410df84e7d1')
  }
}

module expertiseReader 'expertise-reader.bicep' = {
  name: 'gmg-mcp-expertise-reader'
  params: {
    workerName: identity.name
    directoryStorageName: directoryStorage.name
  }
  dependsOn: [identity]
}

resource deskConsentAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: consent
  name: guid(consent.id, deskPrincipalId, 'desk-consent-contributor')
  properties: {
    principalId: deskPrincipalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'ba92f5b4-2d11-453d-a403-e96b0029c9fe')
  }
}

resource plan 'Microsoft.Web/serverfarms@2024-04-01' = {
  name: '${name}-flex'
  location: location
  kind: 'functionapp'
  sku: {
    name: 'FC1'
    tier: 'FlexConsumption'
  }
  properties: { reserved: true }
}

resource worker 'Microsoft.Web/sites@2024-04-01' = {
  name: name
  location: location
  kind: 'functionapp,linux'
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${identity.id}': {} }
  }
  properties: {
    serverFarmId: plan.id
    httpsOnly: true
    functionAppConfig: {
      runtime: {
        name: 'python'
        version: '3.11'
      }
      deployment: {
        storage: {
          type: 'blobContainer'
          value: '${storage.properties.primaryEndpoints.blob}${packages.name}'
          authentication: {
            type: 'UserAssignedIdentity'
            userAssignedIdentityResourceId: identity.id
          }
        }
      }
      scaleAndConcurrency: {
        alwaysReady: warm ? [{ name: 'http', instanceCount: 1 }] : []
        maximumInstanceCount: 2
        instanceMemoryMB: 2048
        triggers: {
          http: {
            perInstanceConcurrency: 4
          }
        }
      }
    }
    siteConfig: {
      minTlsVersion: '1.2'
      ftpsState: 'Disabled'
      appSettings: [
        { name: 'AzureWebJobsStorage__blobServiceUri', value: storage.properties.primaryEndpoints.blob }
        { name: 'AzureWebJobsStorage__credential', value: 'managedidentity' }
        { name: 'AzureWebJobsStorage__clientId', value: identity.properties.clientId }
        { name: 'AZURE_CLIENT_ID', value: identity.properties.clientId }
        { name: 'GMG_MCP_ENABLED', value: enabled ? '1' : '0' }
        { name: 'GMG_MCP_ORIGIN', value: origin }
        { name: 'GMG_MCP_STORAGE', value: storage.properties.primaryEndpoints.blob }
        { name: 'GMG_MCP_DESK', value: 'https://gmg-agent-auth-flex-4dbcc4d1.azurewebsites.net' }
        { name: 'GMG_BLOB_ACCOUNT_URL', value: directoryStorage.properties.primaryEndpoints.blob }
        { name: 'GMG_FLEX_NETWORK_PILOT_SHA256', value: networkSnapshot }
        { name: 'GMG_EXPERTISE_TABLE_URL', value: directoryStorage.properties.primaryEndpoints.table }
        { name: 'GMG_MCP_DAILY', value: string(dailyLimit) }
        { name: 'GMG_MCP_MEMBER_DAILY', value: string(memberDailyLimit) }
        { name: 'GMG_MCP_MONTHLY', value: string(monthlyLimit) }
      ]
    }
  }
  dependsOn: [
    tokens
    retention
    hostStorageAccess
    directoryReader
    expertiseReader
    deskConsentAccess
  ]
}

output endpoint string = '${origin}/mcp'
output storageAccountUrl string = storage.properties.primaryEndpoints.blob
output identityClientId string = identity.properties.clientId
