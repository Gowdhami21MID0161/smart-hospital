"""Generate the monitoring pack from one definition:

* monitoring/workbooks/*.workbook.json   six Azure Workbook templates (case study section 7.6)
* monitoring/queries/*.kql               query pack: the six reference queries (7.10) + our own
* infra/bicep/modules/workbooks.bicep    deploys the six workbooks with the rest of the platform

    python monitoring/build_monitoring_pack.py

Queries use the workspace-based Application Insights tables (AppRequests, AppDependencies, AppTraces,
AppMetrics, AppAvailabilityResults) plus ContainerAppSystemLogs_CL and AzureMetrics, so every workbook
runs against the Log Analytics workspace. Every panel honours the TimeRange parameter; panels with
per-service data also honour the Service parameter.
"""
from __future__ import annotations

import json
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SVC = "| where AppRoleName in ({Service})"


def m(name: str) -> str:
    """AppMetrics rows for one custom metric."""
    return f'AppMetrics | where Name == "{name}"'


# --------------------------------------------------------------------------------------------- dashboards
DASHBOARDS = [
    {
        "file": "01_platform_service_health",
        "title": "1. Platform and Service Health",
        "audience": "SRE and on-call",
        "panels": [
            ("SLO: gateway availability (target 99.5%)", "tiles",
             'AppAvailabilityResults | summarize availability = round(100.0 * countif(Success == true) / count(), 2) '
             '| extend target = 99.5, status = iff(availability >= 99.5, "met", "BREACHED")'),
            ("SLO: booking requests under 800 ms (target 95%)", "tiles",
             'AppRequests | where AppRoleName == "appointment-service" and Name == "POST /v1/appointments" '
             '| summarize fast = round(100.0 * countif(DurationMs < 800) / count(), 2) '
             '| extend target = 95.0, status = iff(fast >= 95.0, "met", "BREACHED")'),
            ("SLO: booking requests succeeding (target 99%)", "tiles",
             'AppRequests | where AppRoleName == "appointment-service" and Name == "POST /v1/appointments" '
             '| summarize ok = round(100.0 * countif(toint(ResultCode) < 500) / count(), 2) '
             '| extend target = 99.0, status = iff(ok >= 99.0, "met", "BREACHED")'),
            ("Request rate per service", "timechart",
             f"AppRequests {SVC} | summarize requests = count() by bin(TimeGenerated, {{TimeRange:grain}}), AppRoleName"),
            ("Failure rate per service (%)", "timechart",
             f"AppRequests {SVC} | summarize failure_pct = 100.0 * countif(Success == false) / count() "
             f"by bin(TimeGenerated, {{TimeRange:grain}}), AppRoleName"),
            ("p95 latency per service (ms)", "table",
             f"AppRequests {SVC} | summarize p95_ms = percentile(DurationMs, 95), p50_ms = percentile(DurationMs, 50), "
             f"calls = count(), failed = countif(Success == false) by AppRoleName | order by p95_ms desc"),
            ("Replicas per container app", "timechart",
             'AzureMetrics | where ResourceProvider == "MICROSOFT.APP" and MetricName == "Replicas" '
             '| summarize replicas = max(Maximum) by bin(TimeGenerated, {TimeRange:grain}), Resource'),
            ("Restarts and crash signals", "table",
             'ContainerAppSystemLogs_CL | where Reason_s in~ ("BackOff", "ContainerBackOff", "ContainerTerminated", '
             '"ContainerCrashing", "ProbeFailed") | summarize events = count(), last = max(TimeGenerated) '
             'by ContainerAppName_s, Reason_s | order by events desc'),
            ("CPU (cores) per container app", "timechart",
             'AzureMetrics | where ResourceProvider == "MICROSOFT.APP" and MetricName == "UsageNanoCores" '
             '| summarize cores = max(Maximum) / 1e9 by bin(TimeGenerated, {TimeRange:grain}), Resource'),
            ("Memory (MB) per container app", "timechart",
             'AzureMetrics | where ResourceProvider == "MICROSOFT.APP" and MetricName == "WorkingSetBytes" '
             '| summarize mb = max(Maximum) / 1048576 by bin(TimeGenerated, {TimeRange:grain}), Resource'),
            ("Availability test results", "timechart",
             "AppAvailabilityResults | summarize availability = 100.0 * countif(Success == true) / count() "
             "by bin(TimeGenerated, {TimeRange:grain}), Location"),
            ("Deployment revision per app", "table",
             "ContainerAppSystemLogs_CL | where isnotempty(RevisionName_s) | summarize arg_max(TimeGenerated, RevisionName_s) "
             "by ContainerAppName_s | project ContainerAppName_s, current_revision = RevisionName_s, since = TimeGenerated"),
            ("Service dependency map (calls between services)", "table",
             f"AppDependencies {SVC} | where DependencyType has \"http\" | summarize calls = count(), "
             f"failed = countif(Success == false), p95_ms = percentile(DurationMs, 95) by caller = AppRoleName, Target "
             f"| order by calls desc"),
        ],
    },
    {
        "file": "02_api_dependency_performance",
        "title": "2. API and Dependency Performance",
        "audience": "Engineers",
        "panels": [
            ("Top 15 slow operations (p95 ms)", "table",
             f"AppRequests {SVC} | summarize p95_ms = percentile(DurationMs, 95), calls = count() by AppRoleName, Name "
             f"| top 15 by p95_ms desc"),
            ("Error codes by operation", "table",
             f"AppRequests {SVC} | where toint(ResultCode) >= 400 | summarize n = count() by AppRoleName, Name, ResultCode "
             f"| order by n desc"),
            ("Application error codes (structured logs)", "barchart",
             f"AppTraces {SVC} | extend code = tostring(Properties.error_code) | where isnotempty(code) "
             f"| summarize n = count() by code | order by n desc"),
            ("Database query duration p95 (ms)", "timechart",
             f"AppDependencies {SVC} | where DependencyType in~ (\"postgresql\", \"sqlite\", \"SQL\") "
             f"| summarize p95_ms = percentile(DurationMs, 95) by bin(TimeGenerated, {{TimeRange:grain}}), AppRoleName"),
            ("PostgreSQL connections and CPU", "timechart",
             'AzureMetrics | where ResourceProvider == "MICROSOFT.DBFORPOSTGRESQL" and MetricName in ("active_connections", '
             '"cpu_percent") | summarize value = max(Maximum) by bin(TimeGenerated, {TimeRange:grain}), MetricName'),
            ("Outbound dependency failures", "table",
             f"AppDependencies {SVC} | where Success == false | summarize failures = count() by AppRoleName, Target, "
             f"ResultCode | order by failures desc"),
            ("Circuit-breaker events", "table",
             m("sh.circuit_breaker.events") + " | summarize n = sum(Sum) by dependency = tostring(Properties.dependency), "
             "state = tostring(Properties.state)"),
            ("Redis cache hit rate", "text",
             "Redis is optional in the case study and not used by this implementation (no cache tier)."),
        ],
    },
    {
        "file": "03_clinical_operations",
        "title": "3. Clinical Operations",
        "audience": "Administrator and managers",
        "panels": [
            ("Appointments booked by channel", "timechart",
             m("sh.appointments.booked") + " | summarize booked = sum(Sum) by bin(TimeGenerated, {TimeRange:grain}), "
             "channel = tostring(Properties.channel)"),
            ("No-show rate by department (%)", "table",
             "let booked = " + m("sh.appointments.booked") + " | summarize booked = sum(Sum) by department = "
             "tostring(Properties.department); let noshow = " + m("sh.appointments.noshow") + " | summarize noshow = "
             "sum(Sum) by department = tostring(Properties.department); booked | join kind=leftouter noshow on department "
             "| extend noshow_pct = round(100.0 * coalesce(noshow, 0.0) / booked, 1) | project department, booked, "
             "noshow = coalesce(noshow, 0.0), noshow_pct"),
            ("OPD wait time by department (minutes)", "barchart",
             m("sh.opd.wait_ms") + " | summarize avg_min = round(sum(Sum) / sum(ItemCount) / 60000.0, 1), "
             "max_min = round(max(Max) / 60000.0, 1) by department = tostring(Properties.department)"),
            ("OPD wait trend (avg minutes)", "timechart",
             m("sh.opd.wait_ms") + " | summarize avg_min = sum(Sum) / sum(ItemCount) / 60000.0 by "
             "bin(TimeGenerated, {TimeRange:grain}), department = tostring(Properties.department)"),
            ("Lab turnaround (avg minutes) by test group", "barchart",
             m("sh.lab.turnaround_ms") + " | summarize avg_min = round(sum(Sum) / sum(ItemCount) / 60000.0, 1) by "
             "test_group = tostring(Properties.test_group)"),
            ("Critical lab alerts by status", "piechart",
             m("sh.lab.critical_alerts") + " | summarize n = sum(Sum) by status = tostring(Properties.status)"),
            ("Critical alert acknowledgement time (minutes)", "tiles",
             'AppTraces | where AppRoleName == "lab-service" and Message == "lab.critical_acknowledged" '
             "| extend wait_min = todouble(Properties.wait_ms) / 60000.0 | summarize acked = count(), "
             "avg_min = round(avg(wait_min), 1), p95_min = round(percentile(wait_min, 95), 1), "
             "within_5min_pct = round(100.0 * countif(wait_min <= 5) / count(), 1)"),
            ("Bed occupancy by ward (%)", "barchart",
             m("sh.beds.occupancy_ratio") + " | summarize arg_max(TimeGenerated, Sum) by ward = tostring(Properties.ward) "
             "| project ward, occupancy_pct = round(100.0 * Sum, 0)"),
            ("Prescriptions issued and stock alerts", "timechart",
             'AppMetrics | where Name in ("sh.prescriptions.issued", "sh.pharmacy.stock_low") | summarize n = sum(Sum) '
             "by bin(TimeGenerated, {TimeRange:grain}), Name"),
            ("Invoices generated by type", "piechart",
             m("sh.invoices.generated") + " | summarize n = sum(Sum) by type = tostring(Properties.type)"),
        ],
    },
    {
        "file": "04_messaging_workflow",
        "title": "4. Messaging and Workflow",
        "audience": "Engineers and SRE",
        "panels": [
            ("SLO: events processed without dead-lettering (target 99.9%)", "tiles",
             "let consumed = toscalar(" + m("sh.events.consumed") + " | summarize sum(Sum)); let dead = toscalar("
             + m("sh.events.dead_lettered") + " | summarize sum(Sum)); print ok_pct = round(100.0 * (consumed - "
             "coalesce(dead, 0.0)) / max_of(consumed, 1.0), 3), target = 99.9"),
            ("SLO: lab results delivered to EMR within 60 s (target 95%)", "tiles",
             'AppDependencies | where Name == "event.consume" and AppRoleName == "emr-service" and '
             'tostring(Properties.event_type) == "LabResultReady" | summarize within_60s = round(100.0 * '
             "countif(todouble(Properties.latency_ms) < 60000 or isempty(Properties.latency_ms)) / count(), 2) "
             "| extend target = 95.0"),
            ("Active and dead-letter messages (Service Bus)", "timechart",
             'AzureMetrics | where ResourceProvider == "MICROSOFT.SERVICEBUS" and MetricName in ("ActiveMessages", '
             '"DeadletteredMessages") | summarize value = max(Maximum) by bin(TimeGenerated, {TimeRange:grain}), MetricName'),
            ("Published vs consumed per event type", "table",
             "let pub = " + m("sh.events.published") + " | summarize published = sum(Sum) by event_type = "
             "tostring(Properties.event_type); let con = " + m("sh.events.consumed") + " | summarize consumed = sum(Sum) "
             "by event_type = tostring(Properties.event_type); pub | join kind=fullouter con on event_type "
             "| project event_type = coalesce(event_type, event_type1), published = coalesce(published, 0.0), "
             "consumed = coalesce(consumed, 0.0)"),
            ("Event end-to-end latency (ms, avg and max)", "table",
             m("sh.events.latency_ms") + " | summarize avg_ms = round(sum(Sum) / sum(ItemCount), 0), max_ms = max(Max) "
             "by event_type = tostring(Properties.event_type) | order by max_ms desc"),
            ("Dead-lettered events by type and service", "table",
             m("sh.events.dead_lettered") + " | summarize n = sum(Sum) by event_type = tostring(Properties.event_type), "
             "service = tostring(Properties.service)"),
            ("Outbox backlog (unpublished rows)", "timechart",
             m("sh.events.outbox_pending") + " | summarize pending = max(Max) by bin(TimeGenerated, {TimeRange:grain}), "
             "service = tostring(Properties.service)"),
            ("Admission saga progress (events per stage)", "barchart",
             m("sh.events.published") + ' | where tostring(Properties.event_type) in ("PatientAdmitted", '
             '"PatientDischarged", "InvoiceGenerated", "PaymentReceived", "AdmissionCancelled") | summarize n = sum(Sum) '
             "by stage = tostring(Properties.event_type)"),
            ("Discharge workflows (orchestrator spans)", "table",
             'AppDependencies | where Name == "workflow.discharge" | summarize runs = count(), failed = '
             "countif(Success == false), p95_ms = percentile(DurationMs, 95)"),
        ],
    },
    {
        "file": "05_agents_llm",
        "title": "5. Agents and LLM",
        "audience": "Tech lead and AI engineers",
        "params_extra": [{"name": "PricePer1K", "label": "Price per 1K tokens (USD)", "value": "0.0006"}],
        "panels": [
            ("SLO: agent requests without system error (target 97%)", "tiles",
             m("sh.agent.runs") + ' | summarize ok_pct = round(100.0 * sumif(Sum, tostring(Properties.status) != '
             '"failed") / sum(Sum), 2) | extend target = 97.0'),
            ("Runs by agent and status", "barchart",
             m("sh.agent.runs") + " | summarize runs = sum(Sum) by agent = tostring(Properties.agent), "
             "status = tostring(Properties.status)"),
            ("Agent duration p50 / p95 (ms)", "table",
             'AppDependencies | where Name == "agent.run" | summarize p50_ms = percentile(DurationMs, 50), '
             "p95_ms = percentile(DurationMs, 95), runs = count() by agent = tostring(Properties.agent) | order by p95_ms desc"),
            ("Guardrail blocks by rule", "barchart",
             m("sh.agent.guardrail_blocks") + " | summarize blocks = sum(Sum) by rule = tostring(Properties.rule), "
             "agent = tostring(Properties.agent)"),
            ("Human approvals by outcome", "piechart",
             m("sh.agent.approvals") + " | summarize n = sum(Sum) by outcome = tostring(Properties.outcome)"),
            ("Approval wait (minutes) by agent", "barchart",
             m("sh.agent.approval_wait_ms") + " | summarize avg_min = round(sum(Sum) / sum(ItemCount) / 60000.0, 1), "
             "max_min = round(max(Max) / 60000.0, 1) by agent = tostring(Properties.agent)"),
            ("Tokens and estimated cost per agent per day", "table",
             m("sh.llm.tokens") + " | summarize tokens = sum(Sum) by day = bin(TimeGenerated, 1d), agent = "
             "tostring(Properties.agent), kind = tostring(Properties.kind) | extend est_cost_usd = round(tokens / 1000.0 "
             "* todouble('{PricePer1K}'), 4) | order by day desc"),
            ("Model latency (ms) and calls", "timechart",
             'AppDependencies | where Name == "llm.call" | summarize p95_ms = percentile(DurationMs, 95), calls = count() '
             "by bin(TimeGenerated, {TimeRange:grain})"),
            ("Model errors and 429 rate", "table",
             'let calls = toscalar(AppDependencies | where Name == "llm.call" | count); ' + m("sh.llm.errors")
             + " | summarize n = sum(Sum) by code = tostring(Properties.code) | extend pct_of_calls = round(100.0 * n / "
             "max_of(calls, 1), 2)"),
            ("RAG latency and empty-result rate", "table",
             'AppDependencies | where Name == "rag.retrieve" | summarize p95_ms = percentile(DurationMs, 95), calls = '
             "count(), empty_pct = round(100.0 * countif(toint(Properties.hits) == 0) / count(), 1) by index = "
             "tostring(Properties.index)"),
            ("MCP tool calls by tool", "table",
             'AppDependencies | where Name == "tool.call" | summarize calls = count(), failed = countif(Success == false), '
             "p95_ms = percentile(DurationMs, 95) by tool = tostring(Properties.tool) | order by calls desc"),
        ],
    },
    {
        "file": "06_security_audit",
        "title": "6. Security and Audit",
        "audience": "Security and compliance (restricted access)",
        "panels": [
            ("Failed logins and token errors", "timechart",
             'AppTraces | where Message in ("auth.login_failed", "auth.failed") | summarize n = count() by '
             "bin(TimeGenerated, {TimeRange:grain}), Message"),
            ("Authentication failures by reason (metric)", "barchart",
             m("sh.auth.failures") + " | summarize n = sum(Sum) by reason = tostring(Properties.reason), "
             "service = tostring(Properties.service)"),
            ("403 forbidden by role and service", "table",
             f'AppTraces {SVC} | where Message == "access.denied" | summarize attempts = count() by '
             f"role = tostring(Properties.user_role), AppRoleName | order by attempts desc"),
            ("Access to restricted records by role", "table",
             f'AppTraces {SVC} | where tostring(Properties.audit) =~ "true" | summarize events = count() by '
             f"role = tostring(Properties.user_role), resource = tostring(Properties.resource_type), "
             f"action = tostring(Properties.action) | order by events desc"),
            ("After-hours access to restricted records (20:00-08:00 IST)", "table",
             'AppTraces | where tostring(Properties.audit) =~ "true" | extend hour_ist = hourofday(TimeGenerated + 5h30m) '
             "| where hour_ist >= 20 or hour_ist < 8 | summarize events = count() by role = tostring(Properties.user_role), "
             "AppRoleName"),
            ("Unusual access volume (per role per hour vs average)", "table",
             'AppTraces | where tostring(Properties.audit) =~ "true" | summarize n = count() by role = '
             "tostring(Properties.user_role), hour = bin(TimeGenerated, 1h) | summarize peak = max(n), avg_per_hour = "
             "round(avg(n), 1) by role | extend ratio = round(peak / max_of(avg_per_hour, 1.0), 1) | order by ratio desc"),
            ("Audit-event volume", "timechart",
             'AppTraces | where tostring(Properties.audit) =~ "true" | summarize n = count() by bin(TimeGenerated, '
             "{TimeRange:grain}), AppRoleName"),
            ("Agent guardrail blocks (possible abuse)", "table",
             m("sh.agent.guardrail_blocks") + ' | where tostring(Properties.rule) in ("prompt_injection", '
             '"patient_scope", "data_leakage", "tool_not_allowed") | summarize n = sum(Sum) by rule = '
             "tostring(Properties.rule)"),
        ],
    },
]

# --------------------------------------------------------------------------------------------- query pack
REFERENCE_QUERIES = {
    "01_failure_rate_per_service": (
        "Failure rate per service (reference 1)",
        "AppRequests\n| where TimeGenerated > ago(24h)\n| summarize total = count(), failed = countif(Success == false) "
        "by bin(TimeGenerated, 15m), AppRoleName\n| extend failure_rate = todouble(failed) / total\n| render timechart"),
    "02_p95_latency_by_operation": (
        "p95 latency by operation (reference 2)",
        "AppRequests\n| where TimeGenerated > ago(6h)\n| summarize p95_ms = percentile(DurationMs, 95), calls = count() "
        "by AppRoleName, Name\n| top 15 by p95_ms desc"),
    "03_follow_business_flow": (
        "Follow one business flow across services (reference 3). Replace the correlation id.",
        "let cid = 'c-8841';\nunion AppTraces, AppRequests, AppDependencies\n| where tostring(Properties.correlation_id) == cid "
        "or OperationId in ((AppTraces | where tostring(Properties.correlation_id) == cid | distinct OperationId))\n"
        "| project TimeGenerated, AppRoleName, Type, Name, Message, DurationMs, Success\n| order by TimeGenerated asc"),
    "04_agent_runs_blocks_approvals": (
        "Agent runs, blocks and approvals (reference 4)",
        "AppMetrics\n| where Name in ('sh.agent.runs', 'sh.agent.guardrail_blocks', 'sh.agent.approvals')\n"
        "| summarize total = sum(Sum) by Name, agent = tostring(Properties.agent), bin(TimeGenerated, 1h)"),
    "05_forbidden_access_by_role": (
        "Forbidden access attempts by role (reference 5)",
        "AppTraces\n| where Message has 'access.denied' and TimeGenerated > ago(24h)\n"
        "| summarize attempts = count() by tostring(Properties.user_role), AppRoleName\n| order by attempts desc"),
    "06_servicebus_dead_letters": (
        "Service Bus dead-letter messages (reference 6, platform metric)",
        "AzureMetrics\n| where ResourceProvider == 'MICROSOFT.SERVICEBUS' and MetricName == 'DeadletteredMessages'\n"
        "| summarize max_dead = max(Maximum) by bin(TimeGenerated, 5m), Resource"),
}
OWN_QUERIES = {
    "07_slowest_endpoints_last_hour": (
        "Own: slowest endpoints in the last hour with their slowest trace id",
        "AppRequests\n| where TimeGenerated > ago(1h)\n| summarize p95_ms = percentile(DurationMs, 95), "
        "slowest = arg_max(DurationMs, OperationId) by AppRoleName, Name\n| top 10 by p95_ms desc"),
    "08_saga_progress": (
        "Own: admission-to-invoice saga progress per admission (pseudonymous patient_ref only)",
        "AppTraces\n| where Message == 'event.consumed' and tostring(Properties.event_type) in "
        "('PatientAdmitted', 'PatientDischarged', 'InvoiceGenerated', 'AdmissionCancelled')\n"
        "| summarize stages = make_set(tostring(Properties.event_type)), last = max(TimeGenerated) "
        "by patient_ref = tostring(Properties.patient_ref)\n| extend complete = set_has_element(stages, 'InvoiceGenerated')\n"
        "| order by last desc"),
    "09_approvals_waiting": (
        "Own: human approvals requested vs decided per agent (approval backlog)",
        "let requested = AppTraces | where Message == 'approval.requested' | summarize requested = count() "
        "by agent = tostring(Properties.agent);\nlet decided = AppMetrics | where Name == 'sh.agent.approvals' "
        "| summarize decided = sum(Sum) by agent = tostring(Properties.agent);\nrequested | join kind=leftouter decided "
        "on agent | extend waiting = requested - coalesce(decided, 0.0)"),
    "10_critical_alert_timeline": (
        "Own: critical lab value timeline (detected -> sent -> acknowledged) per alert",
        "AppTraces\n| where AppRoleName == 'lab-service' and Message in ('lab.critical_detected', "
        "'lab.critical_acknowledged', 'lab.critical_alert_late')\n"
        "| summarize detected = minif(TimeGenerated, Message == 'lab.critical_detected'), acked = minif(TimeGenerated, "
        "Message == 'lab.critical_acknowledged'), late = countif(Message == 'lab.critical_alert_late') "
        "by alert_id = tostring(Properties.alert_id)\n| extend to_ack_s = datetime_diff('second', acked, detected)\n"
        "| order by detected desc"),
    "11_notification_failures": (
        "Own: notifications that failed or are retrying, by template and channel",
        "AppMetrics\n| where Name == 'sh.notifications.sent'\n| summarize n = sum(Sum) by template = "
        "tostring(Properties.template), status = tostring(Properties.status)\n| where status != 'sent'"),
    "12_telemetry_privacy_probe": (
        "Own: privacy probe (test T9). Must return no rows. Replace with synthetic names from data/.",
        "let probes = dynamic(['Asha', 'Verma', 'Ravi', 'Iyer', '+91-90000', '@example.test']);\n"
        "union AppTraces, AppRequests, AppDependencies, AppExceptions\n| where TimeGenerated > ago(7d)\n"
        "| extend blob = strcat(tostring(Properties), ' ', Message, ' ', Name, ' ', Url)\n"
        "| where blob has_any (probes)\n| take 20"),
    "13_error_codes_by_service": (
        "Own: error taxonomy codes by service (monitoring/error_catalogue.md)",
        "AppTraces\n| extend code = tostring(Properties.error_code)\n| where isnotempty(code)\n"
        "| summarize n = count(), last = max(TimeGenerated) by AppRoleName, code\n| order by n desc"),
}


# --------------------------------------------------------------------------------------------- builders
_counter = iter(range(1_000_000))


def _id() -> str:
    """Stable ids so regenerating the pack gives an identical diff."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"smarthospital/{next(_counter)}"))

VIS = {"timechart": "timechart", "table": "table", "barchart": "barchart", "piechart": "piechart", "tiles": "tiles"}


def workbook(d: dict) -> dict:
    params = [
        {"id": _id(), "version": "KqlParameterItem/1.0", "name": "TimeRange", "label": "Time range", "type": 4,
         "isRequired": True, "value": {"durationMs": 86400000},
         "typeSettings": {"selectableValues": [{"durationMs": v} for v in
                                               (900000, 3600000, 14400000, 43200000, 86400000, 259200000, 604800000,
                                                2592000000)], "allowCustom": True}},
        {"id": _id(), "version": "KqlParameterItem/1.0", "name": "Service", "label": "Service", "type": 2,
         "multiSelect": True, "quote": "'", "delimiter": ",", "isRequired": False,
         "query": "AppRequests | distinct AppRoleName | order by AppRoleName asc",
         "typeSettings": {"additionalResourceOptions": ["value::all"], "showDefault": False},
         "defaultValue": "value::all", "queryType": 0, "resourceType": "microsoft.operationalinsights/workspaces"},
    ]
    for p in d.get("params_extra", []):
        params.append({"id": _id(), "version": "KqlParameterItem/1.0", "name": p["name"], "label": p["label"],
                       "type": 1, "value": p["value"]})
    items = [
        {"type": 1, "name": "header", "content": {"json": f"## {d['title']}\nAudience: {d['audience']}. Synthetic data "
                                                          "only; no patient names or clinical text in telemetry."}},
        {"type": 9, "name": "parameters", "content": {"version": "KqlParameterItem/1.0", "parameters": params,
                                                      "style": "pills", "queryType": 0,
                                                      "resourceType": "microsoft.operationalinsights/workspaces"}},
    ]
    for i, (title, vis, query) in enumerate(d["panels"]):
        if vis == "text":
            items.append({"type": 1, "name": f"note{i}", "content": {"json": f"**{title}**: {query}"},
                          "customWidth": "50"})
            continue
        items.append({
            "type": 3, "name": f"panel{i}", "customWidth": "33" if vis == "tiles" else "50",
            "content": {"version": "KqlItem/1.0", "query": query, "size": 0, "title": title,
                        "timeContextFromParameter": "TimeRange", "queryType": 0,
                        "resourceType": "microsoft.operationalinsights/workspaces", "visualization": VIS[vis]},
        })
    return {"version": "Notebook/1.0", "items": items, "fallbackResourceIds": [],
            "$schema": "https://github.com/Microsoft/Application-Insights-Workbooks/blob/master/schema/workbook.json"}


def main() -> None:
    wb_dir = ROOT / "monitoring" / "workbooks"
    q_dir = ROOT / "monitoring" / "queries"
    wb_dir.mkdir(parents=True, exist_ok=True)
    q_dir.mkdir(parents=True, exist_ok=True)
    bicep = ["// GENERATED by monitoring/build_monitoring_pack.py - do not edit by hand.",
             "param location string", "param workspaceId string", "param tags object = {}", ""]
    for n, d in enumerate(DASHBOARDS, 1):
        path = wb_dir / f"{d['file']}.workbook.json"
        path.write_text(json.dumps(workbook(d), indent=2), encoding="utf-8")
        bicep += [f"resource wb{n} 'Microsoft.Insights/workbooks@2023-06-01' = {{",
                  f"  name: guid(resourceGroup().id, '{d['file']}')",
                  "  location: location", "  tags: tags", "  kind: 'shared'", "  properties: {",
                  f"    displayName: 'CityCare - {d['title']}'", "    category: 'workbook'", "    sourceId: workspaceId",
                  f"    serializedData: loadTextContent('../../../monitoring/workbooks/{d['file']}.workbook.json')",
                  "  }", "}", ""]
    (ROOT / "infra" / "bicep" / "modules" / "workbooks.bicep").write_text("\n".join(bicep), encoding="utf-8")
    for name, (title, kql) in {**REFERENCE_QUERIES, **OWN_QUERIES}.items():
        (q_dir / f"{name}.kql").write_text(f"// {title}\n{kql}\n", encoding="utf-8")
    print(f"{len(DASHBOARDS)} workbooks, {len(REFERENCE_QUERIES) + len(OWN_QUERIES)} queries written")


if __name__ == "__main__":
    main()
