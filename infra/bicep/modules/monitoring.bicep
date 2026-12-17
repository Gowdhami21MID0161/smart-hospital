// Alert rules of case-study section 7.7 + action group + availability test.
// Every alert names its runbook section (monitoring/runbook.md). KQL table and column names follow the
// Application Insights schema produced by azure-monitor-opentelemetry; confirm them in the Logs blade.
param location string
param prefix string
param appInsightsId string
param logsId string
param serviceBusId string
param postgresId string
param alertEmail string
@description('Public gateway URL for the availability test; empty skips the test')
param gatewayUrl string = ''
param dailyTokenBudget int = 500000
param tags object = {}

resource ag 'Microsoft.Insights/actionGroups@2023-01-01' = {
  name: '${prefix}-oncall'
  location: 'global'
  tags: tags
  properties: {
    groupShortName: 'sh-oncall'
    enabled: true
    emailReceivers: [{ name: 'oncall', emailAddress: alertEmail, useCommonAlertSchema: true }]
  }
}

// ---------------------------------------------------------------- log (KQL) alerts on Application Insights
var appAlerts = [
  {
    name: 'high-failure-rate'
    severity: 2
    runbook: 'service-down-or-high-failure-rate'
    window: 'PT5M'
    column: 'pct'
    threshold: 5
    query: 'requests | summarize total = count(), failed = countif(success == false) by cloud_RoleName | where total >= 20 | extend pct = 100.0 * failed / total | summarize pct = max(pct)'
  }
  {
    name: 'booking-latency'
    severity: 3
    runbook: 'booking-latency'
    window: 'PT10M'
    column: 'p95'
    threshold: 800
    query: 'requests | where cloud_RoleName == "appointment-service" and name == "POST /v1/appointments" | summarize p95 = percentile(duration, 95)'
  }
  {
    name: 'dead-letter-messages'
    severity: 2
    runbook: 'dead-letter-messages'
    window: 'PT10M'
    column: 'n'
    threshold: 5
    query: 'customMetrics | where name == "sh.events.dead_lettered" | summarize n = sum(valueSum)'
  }
  {
    name: 'event-backlog'
    severity: 2
    runbook: 'event-backlog'
    window: 'PT5M'
    column: 'p95'
    threshold: 120000
    query: 'customMetrics | where name == "sh.events.latency_ms" | where tostring(customDimensions.event_type) in ("LabOrdered", "LabResultReady", "CriticalLabValueDetected", "PrescriptionIssued") | summarize p95 = max(valueMax)'
  }
  {
    name: 'critical-lab-alert-late'
    severity: 0 // "Sev 1" in the case study's 1-based scale
    runbook: 'critical-lab-alert-late'
    window: 'PT5M'
    column: 'late'
    threshold: 0
    query: 'customMetrics | where name == "sh.lab.critical_alerts" | where tostring(customDimensions.status) == "late" | summarize late = sum(valueSum)'
  }
  {
    name: 'llm-throttling'
    severity: 3
    runbook: 'llm-throttling'
    window: 'PT10M'
    column: 'pct'
    threshold: 10
    query: 'let calls = toscalar(dependencies | where name == "llm.call" | count); customMetrics | where name == "sh.llm.errors" and tostring(customDimensions.code) == "429" | summarize throttled = sum(valueSum) | extend pct = iff(calls == 0, 0.0, 100.0 * throttled / calls) | project pct'
  }
  {
    name: 'guardrail-spike'
    severity: 3
    runbook: 'guardrail-spike'
    window: 'P1D'
    column: 'ratio'
    threshold: 3
    query: 'let blocks = customMetrics | where name == "sh.agent.guardrail_blocks"; let baseline = toscalar(blocks | summarize sum(valueSum) / 96.0); blocks | where timestamp > ago(15m) | summarize n = sum(valueSum) | extend ratio = n / max_of(baseline, 1.0) | project ratio'
  }
  {
    name: 'suspicious-access'
    severity: 1
    runbook: 'suspicious-access'
    window: 'PT5M'
    column: 'n'
    threshold: 10
    query: 'traces | where message in ("access.denied", "auth.failed", "auth.login_failed") | summarize n = count() by role = tostring(customDimensions.user_role), cloud_RoleName | summarize n = max(n)'
  }
  {
    name: 'suspicious-after-hours'
    severity: 1
    runbook: 'suspicious-access'
    window: 'PT15M'
    column: 'n'
    threshold: 0
    query: 'traces | where tostring(customDimensions.audit) =~ "true" and tostring(customDimensions.resource_type) in ("encounter", "lab_result", "prescription", "diagnosis", "note", "note_history", "patient_contact", "summary") | extend hour_ist = hourofday(timestamp + 5h30m) | where hour_ist >= 20 or hour_ist < 8 | where tostring(customDimensions.user_role) !in ("doctor", "nurse") | summarize n = count()'
  }
  {
    name: 'token-budget-80pct'
    severity: 3
    runbook: 'token-or-cost-budget'
    window: 'P1D'
    column: 'tokens'
    threshold: dailyTokenBudget * 8 / 10
    query: 'customMetrics | where name == "sh.llm.tokens" | summarize tokens = sum(valueSum)'
  }
  {
    name: 'token-budget'
    severity: 3
    runbook: 'token-or-cost-budget'
    window: 'P1D'
    column: 'tokens'
    threshold: dailyTokenBudget
    query: 'customMetrics | where name == "sh.llm.tokens" | summarize tokens = sum(valueSum)'
  }
  {
    name: 'approval-expired'
    severity: 3
    runbook: 'approval-expired'
    window: 'PT30M'
    column: 'n'
    threshold: 0
    query: 'customMetrics | where name == "sh.agent.approvals" | where tostring(customDimensions.outcome) == "expired" | summarize n = sum(valueSum)'
  }
]

resource appRules 'Microsoft.Insights/scheduledQueryRules@2023-03-15-preview' = [for a in appAlerts: {
  name: '${prefix}-${a.name}'
  location: location
  tags: tags
  properties: {
    displayName: a.name
    description: 'Runbook: monitoring/runbook.md#${a.runbook}'
    severity: a.severity
    enabled: true
    scopes: [appInsightsId]
    evaluationFrequency: a.window == 'P1D' ? 'PT15M' : 'PT5M'
    windowSize: a.window
    criteria: {
      allOf: [
        {
          query: a.query
          timeAggregation: 'Maximum'
          metricMeasureColumn: a.column
          operator: 'GreaterThan'
          threshold: a.threshold
          failingPeriods: { numberOfEvaluationPeriods: 1, minFailingPeriodsToAlert: 1 }
        }
      ]
    }
    actions: { actionGroups: [ag.id], customProperties: { runbook: a.runbook } }
    autoMitigate: true
  }
}]

// ---------------------------------------------------------------- container instability (Container Apps system logs)
resource restarts 'Microsoft.Insights/scheduledQueryRules@2023-03-15-preview' = {
  name: '${prefix}-container-instability'
  location: location
  tags: tags
  properties: {
    displayName: 'container-instability'
    description: 'More than 3 restarts in 15 minutes. Runbook: monitoring/runbook.md#container-instability'
    severity: 2
    enabled: true
    scopes: [logsId]
    evaluationFrequency: 'PT5M'
    windowSize: 'PT15M'
    criteria: {
      allOf: [
        {
          query: 'ContainerAppSystemLogs_CL | where Reason_s in~ ("BackOff", "ContainerBackOff", "ContainerTerminated", "ContainerCrashing", "ProbeFailed") | summarize n = count() by ContainerAppName_s | summarize n = max(n)'
          timeAggregation: 'Maximum'
          metricMeasureColumn: 'n'
          operator: 'GreaterThan'
          threshold: 3
          failingPeriods: { numberOfEvaluationPeriods: 1, minFailingPeriodsToAlert: 1 }
        }
      ]
    }
    actions: { actionGroups: [ag.id] }
    autoMitigate: true
  }
}

// ---------------------------------------------------------------- platform metric alerts
var metricAlerts = [
  { name: 'database-cpu', scope: postgresId, metric: 'cpu_percent', threshold: 85, agg: 'Average', window: 'PT10M', severity: 3, runbook: 'database-pressure' }
  { name: 'database-connections', scope: postgresId, metric: 'active_connections', threshold: 40, agg: 'Average', window: 'PT10M', severity: 3, runbook: 'database-pressure' } // 80% of B1ms max (50)
  { name: 'servicebus-backlog', scope: serviceBusId, metric: 'ActiveMessages', threshold: 100, agg: 'Average', window: 'PT5M', severity: 2, runbook: 'event-backlog' }
  { name: 'servicebus-deadletter', scope: serviceBusId, metric: 'DeadletteredMessages', threshold: 0, agg: 'Maximum', window: 'PT15M', severity: 2, runbook: 'dead-letter-messages' }
]

resource mAlerts 'Microsoft.Insights/metricAlerts@2018-03-01' = [for m in metricAlerts: {
  name: '${prefix}-${m.name}'
  location: 'global'
  tags: tags
  properties: {
    description: 'Runbook: monitoring/runbook.md#${m.runbook}'
    severity: m.severity
    enabled: true
    scopes: [m.scope]
    evaluationFrequency: 'PT1M'
    windowSize: m.window
    criteria: {
      'odata.type': 'Microsoft.Azure.Monitor.SingleResourceMultipleMetricCriteria'
      allOf: [
        { name: m.metric, metricName: m.metric, operator: 'GreaterThan', threshold: m.threshold, timeAggregation: m.agg, criterionType: 'StaticThresholdCriterion' }
      ]
    }
    actions: [{ actionGroupId: ag.id }]
  }
}]

// ---------------------------------------------------------------- service down: availability test from 3 locations
resource webtest 'Microsoft.Insights/webtests@2022-06-15' = if (!empty(gatewayUrl)) {
  name: '${prefix}-gateway-health'
  location: location
  tags: union(tags, { 'hidden-link:${appInsightsId}': 'Resource' })
  kind: 'standard'
  properties: {
    SyntheticMonitorId: '${prefix}-gateway-health'
    Name: 'gateway health'
    Enabled: true
    Frequency: 300
    Timeout: 30
    Kind: 'standard'
    RetryEnabled: true
    Locations: [
      { Id: 'emea-nl-ams-azr' }
      { Id: 'us-va-ash-azr' }
      { Id: 'apac-sg-sin-azr' }
    ]
    Request: { RequestUrl: '${gatewayUrl}/health', HttpVerb: 'GET', ParseDependentRequests: false }
    ValidationRules: { ExpectedHttpStatusCode: 200, SSLCheck: true, SSLCertRemainingLifetimeCheck: 7 }
  }
}

resource serviceDown 'Microsoft.Insights/metricAlerts@2018-03-01' = if (!empty(gatewayUrl)) {
  name: '${prefix}-service-down'
  location: 'global'
  tags: tags
  properties: {
    description: 'Gateway health check failing from 2 locations. Runbook: monitoring/runbook.md#service-down-or-high-failure-rate'
    severity: 0
    enabled: true
    scopes: [webtest.id, appInsightsId]
    evaluationFrequency: 'PT1M'
    windowSize: 'PT5M'
    criteria: {
      'odata.type': 'Microsoft.Azure.Monitor.WebtestLocationAvailabilityCriteria'
      webTestId: webtest.id
      componentId: appInsightsId
      failedLocationCount: 2
    }
    actions: [{ actionGroupId: ag.id }]
  }
}

output actionGroupId string = ag.id
