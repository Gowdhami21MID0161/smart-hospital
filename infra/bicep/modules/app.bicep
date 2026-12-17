// One Azure Container App (microservice, agent runtime, MCP server, orchestrator or gateway).
param name string
param location string
param environmentId string
@description('Log Analytics workspace for platform metrics (CPU, memory, restarts, replicas)')
param logsId string
param identityId string
param identityClientId string
param registryServer string
param image string
param external bool = false
param minReplicas int = 1
param maxReplicas int = 3
param cpu string = '0.5'
param memory string = '1Gi'
@description('Plain environment variables: [{ name, value }]')
param env array = []
@description('Key Vault secrets: [{ name (container app secret name), uri (Key Vault secret URI), envName }]')
param kvSecrets array = []
param tags object = {}

var secretEnv = [for s in kvSecrets: { name: s.envName, secretRef: s.name }]

resource app 'Microsoft.App/containerApps@2024-03-01' = {
  name: name
  location: location
  tags: union(tags, { 'azd-service-name': name })
  identity: {
    type: 'UserAssigned'
    userAssignedIdentities: { '${identityId}': {} }
  }
  properties: {
    environmentId: environmentId
    configuration: {
      activeRevisionsMode: 'Single'
      ingress: {
        external: external
        targetPort: 8000
        transport: 'auto'
        allowInsecure: false
      }
      registries: [
        { server: registryServer, identity: identityId }
      ]
      secrets: [for s in kvSecrets: { name: s.name, keyVaultUrl: s.uri, identity: identityId }]
    }
    template: {
      containers: [
        {
          name: name
          image: image
          resources: { cpu: json(cpu), memory: memory }
          env: concat(env, secretEnv, [
            { name: 'AZURE_CLIENT_ID', value: identityClientId } // user-assigned managed identity for SDKs
          ])
          probes: [
            { type: 'Liveness', httpGet: { path: '/health', port: 8000 }, periodSeconds: 15, failureThreshold: 3 }
            { type: 'Readiness', httpGet: { path: '/ready', port: 8000 }, periodSeconds: 10, failureThreshold: 3 }
            { type: 'Startup', httpGet: { path: '/health', port: 8000 }, periodSeconds: 5, failureThreshold: 30 }
          ]
        }
      ]
      scale: {
        minReplicas: minReplicas
        maxReplicas: maxReplicas
        rules: [
          { name: 'http', http: { metadata: { concurrentRequests: '50' } } }
        ]
      }
    }
  }
}

resource diag 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'to-log-analytics'
  scope: app
  properties: {
    workspaceId: logsId
    metrics: [{ category: 'AllMetrics', enabled: true }]
  }
}

output fqdn string = app.properties.configuration.ingress.fqdn
output name string = app.name
