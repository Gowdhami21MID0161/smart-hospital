# Alert rules (case study 7.7)

All rules are deployed by `infra/bicep/modules/monitoring.bicep` and notify the `<prefix>-oncall` action group (email given by `-AlertEmail` to `deploy_azure.ps1`). Each rule carries a `runbook` custom property that points to the matching section of [`../runbook.md`](../runbook.md).

Azure severities are 0-based (0 = Critical), while the case study's are 1-based. So: case-study Sev 1 = Azure 0/1, Sev 2 = Azure 2, Sev 3 = Azure 3.

| Case-study alert | Azure rule(s) | Kind | Condition as implemented | Sev (case study) | Runbook |
|---|---|---|---|---|---|
| Service down | `service-down` + `gateway-health` availability test | metric (web test) | Gateway `/health` fails from 2 of 3 locations (Amsterdam, Virginia, Singapore) within 5 min. "No healthy replica" also appears as probe failures in `container-instability` | 1 | [service-down-or-high-failure-rate](../runbook.md#service-down-or-high-failure-rate) |
| High failure rate | `high-failure-rate` | log | Over 5% failed requests on any service (min 20 requests) over 5 min | 2 | same |
| Booking latency | `booking-latency` | log | p95 of `POST /v1/appointments` on appointment-service over 800 ms over 10 min | 3 | [booking-latency](../runbook.md#booking-latency) |
| Dead-letter messages | `dead-letter-messages`, `servicebus-deadletter` | log + metric | More than 5 dead-lettered in 10 min (app metric `sh.events.dead_lettered`), **or** any dead-letter message present for 15 min (Service Bus `DeadletteredMessages` max > 0 over 15 min) | 2 | [dead-letter-messages](../runbook.md#dead-letter-messages) |
| Event backlog | `event-backlog`, `servicebus-backlog` | log + metric | End-to-end latency (publish → consume, which is the message age at consumption) over 2 min for lab or prescription events, **or** more than 100 active messages | 2 | [event-backlog](../runbook.md#event-backlog) |
| Critical lab alert late | `critical-lab-alert-late` | log | Any `sh.lab.critical_alerts{status=late}`, i.e. the lab watchdog found a critical value not acknowledged within `CRITICAL_ACK_SECONDS` | 1 | [critical-lab-alert-late](../runbook.md#critical-lab-alert-late) |
| Container instability | `container-instability` | log (Log Analytics) | More than 3 BackOff, terminated, crashing or probe-failed events for one app in 15 min (`ContainerAppSystemLogs_CL`) | 2 | [container-instability](../runbook.md#container-instability) |
| Database pressure | `database-cpu`, `database-connections` | metric | Postgres CPU over 85%, or active connections over 40 (80% of the B1ms limit of 50), average over 10 min | 3 | [database-pressure](../runbook.md#database-pressure) |
| LLM throttling | `llm-throttling` | log | `sh.llm.errors{code=429}` over 10% of `llm.call` spans in 10 min | 3 | [llm-throttling](../runbook.md#llm-throttling) |
| Guardrail spike | `guardrail-spike` | log | Guardrail blocks in the last 15 min over 3× the daily 15-min baseline | 3 | [guardrail-spike](../runbook.md#guardrail-spike) |
| Suspicious access | `suspicious-access`, `suspicious-after-hours` | log | More than 10 `access.denied` / `auth.failed` / `auth.login_failed` in 5 min from one role and service, **or** an audited read of clinical records 20:00–08:00 IST by a role other than doctor or nurse | 2 (raised to Azure 1) | [suspicious-access](../runbook.md#suspicious-access) |
| Token or cost budget | `token-budget-80pct`, `token-budget` + Azure budget | log | Daily `sh.llm.tokens` over 80% and over 100% of `dailyTokenBudget` (default 500k). Monthly cost: create an Azure Cost Management budget with 80% and 100% notifications (portal, or `az consumption budget create`) | 3 | [token-or-cost-budget](../runbook.md#token-or-cost-budget) |
| *(extra)* Approval expired | `approval-expired` | log | Any human approval expired in 30 min (`APPROVAL_EXPIRED`) | 3 | [approval-expired](../runbook.md#approval-expired) |

## Checking the rules after a deployment

```powershell
az monitor scheduled-query list -g rg-smarthospital -o table
az monitor metrics alert list -g rg-smarthospital -o table
```

KQL table and column names follow the classic Application Insights schema (`requests`, `customMetrics`, `traces`), because log alerts are scoped to the Application Insights resource. The workbooks use the workspace schema (`AppRequests`, `AppMetrics`, …). If your workspace shows different names, adjust them in the Logs blade first; the case study warns about this too.

## Testing alerts locally

Azure alerts can't fire locally, but every signal behind them can be produced and seen in Grafana (Tempo traces, Prometheus metrics) and Kibana logs:

| Signal | Local reproduction |
|---|---|
| Service down / failure rate | `docker compose stop lab`, then order a lab test; the EMR gets `DEP_UNAVAILABLE` |
| Dead letter | `python tests/resilience/inject_faults.py malformed-event` |
| Suspicious access | `python tests/resilience/inject_faults.py forged-tokens` |
| Critical late | set `CRITICAL_ACK_SECONDS=20` on lab and leave a critical result unacknowledged |
| Guardrail | `python agents/evaluation/run_eval.py --suite injection` |
