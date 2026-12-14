targetScope = 'resourceGroup'

param workerName string
param directoryStorageName string

resource worker 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' existing = {
  name: workerName
}
resource topics 'Microsoft.Storage/storageAccounts/tableServices/tables@2023-05-01' existing = {
  name: '${directoryStorageName}/default/gmgexpertise'
}
resource expertiseReader 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  scope: topics
  name: guid(topics.id, worker.id, 'mcp-expertise-reader')
  properties: {
    principalId: worker.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '76199698-9eea-4c19-bc75-cec21354c6b6')
  }
}
