targetScope = 'resourceGroup'

param name string
param location string = resourceGroup().location
param directoryStorageName string
@description('Existing private storage dedicated to the worker host and deployment packages.')
param workerStorageName string
param deploymentContainerName string
param vaultName string
param apiKeySecretName string
param apiSecretName string
param rosterSecretName string
param additionsSecretName string
param enrichmentSecretName string
param aliasesSecretName string

var secretSettings = {
  GMG_ALMASHINES_API_KEY: apiKeySecretName
  GMG_ALMASHINES_API_SECRET: apiSecretName
  GMG_FLEX_ROSTER_SECRET: rosterSecretName
  GMG_ALMASHINES_ADDITIONS: additionsSecretName
  GMG_ALMASHINES_ENRICHMENT: enrichmentSecretName
  GMG_ALMASHINES_ALIASES: aliasesSecretName
}

resource identity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: '${name}-worker'
  location: location
}
resource workerStorage 'Microsoft.Storage/storageAccounts@2023-05-01' existing = {
  name: workerStorageName
}
resource directoryStorage 'Microsoft.Storage/storageAccounts@2023-05-01' existing = {
  name: directoryStorageName
}
resource directory 'Microsoft.Storage/storageAccounts/blobServices/containers@2023-05-01' existing = {
  name: '${directoryStorage.name}/default/gmg-directory'
}
resource vault 'Microsoft.KeyVault/vaults@2023-07-01' existing = {
  name: vaultName
}
var keyVaultSettings = [for setting in items(secretSettings): {
  name: setting.key
  value: '@Microsoft.KeyVault(SecretUri=https://${vault.name}${environment().suffixes.keyvaultDns}/secrets/${setting.value})'
}]

resource hostStorageAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: workerStorage
  name: guid(workerStorage.id, identity.id, 'functions-host-blob-owner')
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'b7e6dc6d-f1e8-4753-8033-0f276bb0955b')
  }
}
resource directoryAccess 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: directory
  name: guid(directory.id, identity.id, 'sync-directory-contributor')
  properties: {
    principalId: identity.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', 'ba92f5b4-2d11-453d-a403-e96b0029c9fe')
  }
}
// A module gives each role assignment a statically scoped secret resource.
module secretAccess 'secret-access.bicep' = [for setting in items(secretSettings): {
  name: guid(vault.id, setting.key, identity.id)
  params: {
    vaultName: vaultName
    secretName: setting.value
    principalId: identity.properties.principalId
  }
}]

resource plan 'Microsoft.Web/serverfarms@2024-04-01' = {
  name: '${name}-flex'
  location: location
  kind: 'functionapp'
  sku: {
    name: 'FC1'
    tier: 'FlexConsumption'
  }
  properties: {
    reserved: true
  }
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
    keyVaultReferenceIdentity: identity.id
    functionAppConfig: {
      runtime: {
        name: 'python'
        version: '3.11'
      }
      deployment: {
        storage: {
          type: 'blobContainer'
          value: '${workerStorage.properties.primaryEndpoints.blob}${deploymentContainerName}'
          authentication: {
            type: 'UserAssignedIdentity'
            userAssignedIdentityResourceId: identity.id
          }
        }
      }
      scaleAndConcurrency: {
        alwaysReady: []
        maximumInstanceCount: 40
        instanceMemoryMB: 2048
      }
    }
    siteConfig: {
      appSettings: concat([
        { name: 'AzureWebJobs.AlmaShinesDirectorySync.Disabled', value: 'true' }
        { name: 'GMG_ALMASHINES_SYNC_ENABLED', value: 'false' }
        { name: 'AzureWebJobsStorage__blobServiceUri', value: workerStorage.properties.primaryEndpoints.blob }
        { name: 'AzureWebJobsStorage__credential', value: 'managedidentity' }
        { name: 'AzureWebJobsStorage__clientId', value: identity.properties.clientId }
        { name: 'AZURE_CLIENT_ID', value: identity.properties.clientId }
        { name: 'GMG_BLOB_ACCOUNT_URL', value: directoryStorage.properties.primaryEndpoints.blob }
      ], keyVaultSettings)
    }
  }
  dependsOn: [
    hostStorageAccess
    directoryAccess
    secretAccess
  ]
}
