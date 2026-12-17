// CityCare Smart Hospital - Azure infrastructure (resource-group scope).
//
// Two-phase deployment (see scripts/deploy_azure.ps1):
//   1. deployApps=false  -> platform: monitoring, registry, identity, Key Vault, Postgres, Service Bus, AI
//   2. images are built into ACR (az acr build), then deployApps=true -> Container Apps
targetScope = 'resourceGroup'

@description('Short environment name used in resource names, e.g. dev')
@maxLength(8)
param envName string = 'dev'
param location string = resourceGroup().location
@description('Region for Azure OpenAI (model availability differs by region)')
param openAiLocation string = location
param deployApps bool = false
param imageTag string = 'latest'
param deployOpenAI bool = true
param openAiModel string = 'gpt-4o-mini'
param openAiModelVersion string = '2024-07-18'
param openAiCapacity int = 20
param deploySearch bool = true
param deployApim bool = false
@description('Daily LLM token budget across agents (alert threshold)')
param dailyTokenBudget int = 500000
@description('Email that receives alert notifications')
param alertEmail string
param postgresAdmin string = 'shadmin'
@secure()
param postgresPassword string
@secure()
param serviceClientSecret string
@secure()
param patientRefHmacKey string
@secure()
@description('Password given to the synthetic demo users')
param seedPassword string

var suffix = toLower(uniqueString(resourceGroup().id, envName))
var prefix = 'sh-${envName}'
var tags = { project: 'citycare-smart-hospital', environment: envName, data: 'synthetic-only' }

// ------------------------------------------------------------------ monitoring
resource logs 'Microsoft.OperationalInsights/workspaces@2023-09-01' = {
  name: '${prefix}-logs'
  location: location
  tags: tags
  properties: { sku: { name: 'PerGB2018' }, retentionInDays: 30 }
}

resource appInsights 'Microsoft.Insights/components@2020-02-02' = {
  name: '${prefix}-appi'
  location: location
  tags: tags
  kind: 'web'
  properties: { Application_Type: 'web', WorkspaceResourceId: logs.id, DisableIpMasking: false }
}

// ------------------------------------------------------------------ identity + registry
resource uami 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: '${prefix}-apps-id'
  location: location
  tags: tags
}

resource acr 'Microsoft.ContainerRegistry/registries@2023-07-01' = {
  name: 'shacr${suffix}'
  location: location
  tags: tags
  sku: { name: 'Basic' }
  properties: { adminUserEnabled: false }
}

var roles = {
  acrPull: '7f951dda-4ed3-4680-a7ca-43fe172d538d'
  serviceBusDataOwner: '090c5cfd-751d-490a-894a-3ce6f1109419'
  keyVaultSecretsUser: '4633458b-17de-408a-b874-0445c86b69e6'
  openAiUser: '5e0bd9bd-7b93-4f28-af87-19fc36ad61bd'
  searchIndexReader: '1407120a-92aa-4202-b7e9-c0e197c71c8f'
}

resource acrPull 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(acr.id, uami.id, roles.acrPull)
  scope: acr
  properties: {
    principalId: uami.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.acrPull)
  }
}

// ------------------------------------------------------------------ Key Vault (secrets never in code)
resource kv 'Microsoft.KeyVault/vaults@2023-07-01' = {
  name: 'sh-kv-${suffix}'
  location: location
  tags: tags
  properties: {
    tenantId: subscription().tenantId
    sku: { family: 'A', name: 'standard' }
    enableRbacAuthorization: true
    enableSoftDelete: true
    softDeleteRetentionInDays: 7
  }
}

resource kvRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(kv.id, uami.id, roles.keyVaultSecretsUser)
  scope: kv
  properties: {
    principalId: uami.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.keyVaultSecretsUser)
  }
}

var secretValues = {
  'postgres-password': postgresPassword
  'service-client-secret': serviceClientSecret
  'patient-ref-hmac-key': patientRefHmacKey
  'seed-password': seedPassword
}

resource secrets 'Microsoft.KeyVault/vaults/secrets@2023-07-01' = [for s in items(secretValues): {
  parent: kv
  name: s.key
  properties: { value: s.value }
}]

resource aiSecret 'Microsoft.KeyVault/vaults/secrets@2023-07-01' = {
  parent: kv
  name: 'appinsights-connection-string'
  properties: { value: appInsights.properties.ConnectionString }
}

// ------------------------------------------------------------------ PostgreSQL (database per service)
var databases = [
  'identity_db', 'patient_db', 'doctor_staff_db', 'appointment_db', 'emr_db', 'lab_db', 'pharmacy_db'
  'billing_db', 'bed_ward_db', 'notification_db', 'orchestrator_db'
]

resource pg 'Microsoft.DBforPostgreSQL/flexibleServers@2022-12-01' = {
  name: '${prefix}-pg-${suffix}'
  location: location
  tags: tags
  sku: { name: 'Standard_B1ms', tier: 'Burstable' }
  properties: {
    version: '16'
    administratorLogin: postgresAdmin
    administratorLoginPassword: postgresPassword
    storage: { storageSizeGB: 32 }
    backup: { backupRetentionDays: 7, geoRedundantBackup: 'Disabled' }
    highAvailability: { mode: 'Disabled' }
  }
}

resource pgAllowAzure 'Microsoft.DBforPostgreSQL/flexibleServers/firewallRules@2022-12-01' = {
  parent: pg
  name: 'AllowAzureServices'
  properties: { startIpAddress: '0.0.0.0', endIpAddress: '0.0.0.0' }
}

@batchSize(1)
resource pgDbs 'Microsoft.DBforPostgreSQL/flexibleServers/databases@2022-12-01' = [for db in databases: {
  parent: pg
  name: db
  properties: { charset: 'UTF8', collation: 'en_US.utf8' }
}]

// ------------------------------------------------------------------ Service Bus (topics + subscriptions = events/topology.json)
var topology = loadJsonContent('../../events/topology.json')
var subscriptionPairs = flatten(map(items(topology.topics), t => map(t.value, s => { topic: t.key, sub: s })))

resource sb 'Microsoft.ServiceBus/namespaces@2022-10-01-preview' = {
  name: '${prefix}-sb-${suffix}'
  location: location
  tags: tags
  sku: { name: 'Standard', tier: 'Standard' }
  properties: { disableLocalAuth: true, minimumTlsVersion: '1.2' }
}

resource topics 'Microsoft.ServiceBus/namespaces/topics@2022-10-01-preview' = [for t in items(topology.topics): {
  parent: sb
  name: t.key
  properties: {
    requiresDuplicateDetection: true
    duplicateDetectionHistoryTimeWindow: 'PT10M'
    defaultMessageTimeToLive: 'P7D'
  }
}]

resource subs 'Microsoft.ServiceBus/namespaces/topics/subscriptions@2022-10-01-preview' = [for p in subscriptionPairs: {
  name: '${sb.name}/${p.topic}/${p.sub}'
  properties: {
    maxDeliveryCount: topology.max_delivery_count
    lockDuration: 'PT1M'
    deadLetteringOnMessageExpiration: true
    deadLetteringOnFilterEvaluationExceptions: true
  }
  dependsOn: [topics]
}]

resource sbRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = {
  name: guid(sb.id, uami.id, roles.serviceBusDataOwner)
  scope: sb
  properties: {
    principalId: uami.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.serviceBusDataOwner)
  }
}

// platform metrics/logs into Log Analytics (dashboards 1, 2 and 4 read AzureMetrics)
resource sbDiag 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'to-log-analytics'
  scope: sb
  properties: {
    workspaceId: logs.id
    metrics: [{ category: 'AllMetrics', enabled: true }]
    logs: [{ categoryGroup: 'allLogs', enabled: true }]
  }
}

resource pgDiag 'Microsoft.Insights/diagnosticSettings@2021-05-01-preview' = {
  name: 'to-log-analytics'
  scope: pg
  properties: {
    workspaceId: logs.id
    metrics: [{ category: 'AllMetrics', enabled: true }]
  }
}

// ------------------------------------------------------------------ Azure OpenAI + AI Search (optional)
resource aoai 'Microsoft.CognitiveServices/accounts@2023-05-01' = if (deployOpenAI) {
  name: 'sh-aoai-${suffix}'
  location: openAiLocation
  tags: tags
  kind: 'OpenAI'
  sku: { name: 'S0' }
  properties: { customSubDomainName: 'sh-aoai-${suffix}', publicNetworkAccess: 'Enabled', disableLocalAuth: true }
}

resource aoaiDeployment 'Microsoft.CognitiveServices/accounts/deployments@2023-05-01' = if (deployOpenAI) {
  parent: aoai
  name: openAiModel
  sku: { name: 'GlobalStandard', capacity: openAiCapacity }
  properties: { model: { format: 'OpenAI', name: openAiModel, version: openAiModelVersion } }
}

resource aoaiRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (deployOpenAI) {
  name: guid(resourceGroup().id, 'aoai', uami.id, roles.openAiUser)
  scope: aoai
  properties: {
    principalId: uami.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.openAiUser)
  }
}

resource search 'Microsoft.Search/searchServices@2023-11-01' = if (deploySearch) {
  name: 'sh-search-${suffix}'
  location: location
  tags: tags
  sku: { name: 'basic' }
  properties: { replicaCount: 1, partitionCount: 1, authOptions: { aadOrApiKey: { aadAuthFailureMode: 'http401WithBearerChallenge' } } }
}

resource searchRole 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (deploySearch) {
  name: guid(resourceGroup().id, 'search', uami.id, roles.searchIndexReader)
  scope: search
  properties: {
    principalId: uami.properties.principalId
    principalType: 'ServicePrincipal'
    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roles.searchIndexReader)
  }
}

// ------------------------------------------------------------------ Container Apps
resource cae 'Microsoft.App/managedEnvironments@2024-03-01' = {
  name: '${prefix}-cae'
  location: location
  tags: tags
  properties: {
    appLogsConfiguration: {
      destination: 'log-analytics'
      logAnalyticsConfiguration: { customerId: logs.properties.customerId, sharedKey: logs.listKeys().primarySharedKey }
    }
  }
}

var services = ['identity', 'patient', 'doctor-staff', 'appointment', 'emr', 'lab', 'pharmacy', 'billing', 'bed-ward', 'notification']
var serviceUrls = [for s in services: { name: '${toUpper(replace(s, '-', '_'))}_URL', value: 'http://${s}' }]
var commonEnv = concat(serviceUrls, [
  { name: 'EVENT_BUS', value: 'servicebus' }
  { name: 'SERVICEBUS_NAMESPACE', value: '${sb.name}.servicebus.windows.net' }
  { name: 'JWT_PUBLIC_KEY_URL', value: 'http://identity/.well-known/jwks.json' }
  { name: 'MCP_URL', value: 'http://mcp' }
  { name: 'A2A_BASE_URL', value: 'http://agents/agents' }
  { name: 'ORCHESTRATOR_URL', value: 'http://orchestrator' }
  { name: 'LOG_LEVEL', value: 'INFO' }
  { name: 'AOAI_ENDPOINT', value: deployOpenAI ? aoai!.properties.endpoint : '' }
  { name: 'AOAI_DEPLOYMENT', value: deployOpenAI ? openAiModel : '' }
  { name: 'SEARCH_ENDPOINT', value: deploySearch ? 'https://${search.name}.search.windows.net' : '' }
  { name: 'SEARCH_INDEX', value: 'hospital-kb' }
])
var kvBase = kv.properties.vaultUri
var commonSecrets = [
  { name: 'service-client-secret', uri: '${kvBase}secrets/service-client-secret', envName: 'SERVICE_CLIENT_SECRET' }
  { name: 'patient-ref-hmac-key', uri: '${kvBase}secrets/patient-ref-hmac-key', envName: 'PATIENT_REF_HMAC_KEY' }
  { name: 'appinsights-cs', uri: '${kvBase}secrets/appinsights-connection-string', envName: 'APPLICATIONINSIGHTS_CONNECTION_STRING' }
]
var pgSecret = [{ name: 'postgres-password', uri: '${kvBase}secrets/postgres-password', envName: 'PGPASSWORD' }]
var seedSecret = [{ name: 'seed-password', uri: '${kvBase}secrets/seed-password', envName: 'SEED_PASSWORD' }]
var pgHost = pg.properties.fullyQualifiedDomainName

module serviceApps 'modules/app.bicep' = [for s in services: if (deployApps) {
  name: 'app-${s}'
  params: {
    name: s
    location: location
    tags: tags
    environmentId: cae.id
    logsId: logs.id
    identityId: uami.id
    identityClientId: uami.properties.clientId
    registryServer: acr.properties.loginServer
    image: '${acr.properties.loginServer}/smarthospital/${s}-service:${imageTag}'
    env: concat(commonEnv, [
      { name: 'SERVICE_NAME', value: '${s}-service' }
      { name: 'DATABASE_URL', value: 'postgresql+psycopg://${postgresAdmin}@${pgHost}:5432/${replace(s, '-', '_')}_db?sslmode=require' }
    ])
    kvSecrets: concat(commonSecrets, pgSecret, s == 'identity' ? seedSecret : [])
  }
  dependsOn: [kvRole, acrPull, sbRole, secrets, aiSecret, pgDbs, subs]
}]

var agentImage = '${acr.properties.loginServer}/smarthospital/agents:${imageTag}'
var agentApps = [
  { name: 'mcp', module: 'mcp_servers.main:app', extra: [{ name: 'SERVICE_NAME', value: 'mcp-servers' }], db: false }
  { name: 'agents', module: 'shagents.service:app', extra: [{ name: 'AGENT_NAME', value: 'all' }, { name: 'AGENT_PUBLIC_URL', value: 'http://agents/agents' }], db: false }
  { name: 'orchestrator', module: 'orchestrator.main:app', extra: [{ name: 'SERVICE_NAME', value: 'orchestrator-agent' }], db: true }
]

module agentContainerApps 'modules/app.bicep' = [for a in agentApps: if (deployApps) {
  name: 'app-${a.name}'
  params: {
    name: a.name
    location: location
    tags: tags
    environmentId: cae.id
    logsId: logs.id
    identityId: uami.id
    identityClientId: uami.properties.clientId
    registryServer: acr.properties.loginServer
    image: agentImage
    cpu: '1.0'
    memory: '2Gi'
    env: concat(commonEnv, [{ name: 'APP_MODULE', value: a.module }], a.extra, a.db ? [
      { name: 'DATABASE_URL', value: 'postgresql+psycopg://${postgresAdmin}@${pgHost}:5432/orchestrator_db?sslmode=require' }
    ] : [])
    kvSecrets: concat(commonSecrets, a.db ? pgSecret : [])
  }
  dependsOn: [kvRole, acrPull, sbRole, secrets, aiSecret, pgDbs, subs]
}]

module gateway 'modules/app.bicep' = if (deployApps) {
  name: 'app-gateway'
  params: {
    name: 'gateway'
    location: location
    tags: tags
    environmentId: cae.id
    logsId: logs.id
    identityId: uami.id
    identityClientId: uami.properties.clientId
    registryServer: acr.properties.loginServer
    image: '${acr.properties.loginServer}/smarthospital/gateway:${imageTag}'
    external: true
    maxReplicas: 5
    env: concat(commonEnv, [{ name: 'SERVICE_NAME', value: 'api-gateway' }, { name: 'TRUST_FORWARDED_FOR', value: '1' }])
    kvSecrets: commonSecrets
  }
  dependsOn: [kvRole, acrPull, secrets, aiSecret]
}

// ------------------------------------------------------------------ alerts, APIM
module monitoring 'modules/monitoring.bicep' = {
  name: 'monitoring'
  params: {
    location: location
    tags: tags
    prefix: prefix
    appInsightsId: appInsights.id
    logsId: logs.id
    serviceBusId: sb.id
    postgresId: pg.id
    alertEmail: alertEmail
    gatewayUrl: deployApps ? 'https://${gateway!.outputs.fqdn}' : ''
    dailyTokenBudget: dailyTokenBudget
  }
}

module workbooks 'modules/workbooks.bicep' = {
  name: 'workbooks'
  params: {
    location: location
    tags: tags
    workspaceId: logs.id
  }
}

module apim 'modules/apim.bicep' = if (deployApim && deployApps) {
  name: 'apim'
  params: {
    location: location
    tags: tags
    name: '${prefix}-apim-${suffix}'
    backendUrl: deployApps ? 'https://${gateway!.outputs.fqdn}' : ''
    publisherEmail: alertEmail
  }
}

output acrName string = acr.name
output acrLoginServer string = acr.properties.loginServer
output keyVaultName string = kv.name
output appInsightsName string = appInsights.name
output logAnalyticsWorkspaceId string = logs.properties.customerId
output serviceBusNamespace string = sb.name
output searchName string = deploySearch ? search.name : ''
output openAiEndpoint string = deployOpenAI ? aoai!.properties.endpoint : ''
output gatewayUrl string = deployApps ? 'https://${gateway!.outputs.fqdn}' : ''
