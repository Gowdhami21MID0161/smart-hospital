# CityCare Smart Hospital: on-call runbook (case study 7.11)

**Who this is for:** an on-call engineer who did **not** build the system. Every alert email links to a section below. Each section covers what the alert means, how to confirm it, how to mitigate it, and who to escalate to.

**Basics**
* Resource group `rg-smarthospital` (or what you passed to `deploy_azure.ps1`). The resource prefix is `sh-<suffix>`.
* Dashboards: Azure portal → Monitor → Workbooks → "CityCare - 1…6".
* Follow one request: copy the `correlation_id` from the error body or the alert, then run [`queries/03_follow_business_flow.kql`](queries/03_follow_business_flow.kql) in Log Analytics. Or open the operation in Application Insights → Transaction search.
* Container app names: `<prefix>-<service>`, e.g. `sh-abc123-lab`. The services are identity, patient, doctor-staff, appointment, emr, lab, pharmacy, bed-ward, billing, notification, mcp, agents, orchestrator, gateway.
* Locally: `docker compose ps`, Grafana at http://localhost:3002 (traces: Explore → Tempo), logs with `docker compose logs <svc>`.

Useful commands:

```powershell
# revisions, health and restart of one app
az containerapp revision list -g rg-smarthospital -n sh-abc123-lab -o table
az containerapp revision restart -g rg-smarthospital -n sh-abc123-lab --revision <revision>
# roll back: send all traffic to the previous healthy revision
az containerapp ingress traffic set -g rg-smarthospital -n sh-abc123-lab --revision-weight <previous-revision>=100
# scale out temporarily
az containerapp update -g rg-smarthospital -n sh-abc123-lab --min-replicas 2 --max-replicas 5
# live logs
az containerapp logs show -g rg-smarthospital -n sh-abc123-lab --follow --format text
```

## Escalation contacts

| Role | Covers | Contact (fill in) |
|---|---|---|
| Service owner | the failing microservice; see the ownership table in `README.md` | team channel |
| Platform owner | Service Bus, Postgres, Container Apps environment, Azure OpenAI quota | |
| Clinical lead | anything touching critical lab values or patient safety | |
| Security contact | suspicious access, leaked tokens, data exposure | |

Severity → response: **Sev 1** acknowledge within 5 min, all hands, a status note every 15 min. **Sev 2** acknowledge within 15 min. **Sev 3** next working hour.

---

## service-down-or-high-failure-rate

**Means:** the gateway health check fails from two or more regions, or a service returns over 5% failures.

**Confirm**
1. Workbook 1: the "Failure rate per service" and "Restarts" panels show which service is affected.
2. App Insights → Failures, then sort by exception and result code. `DEP_UNAVAILABLE` on caller X usually means the callee is the real culprit. Use the dependency-map panel to find who calls whom.
3. Was there a recent deployment? Workbook 1, "Deployment revision per app", or `az containerapp revision list`.

**Mitigate:** roll back to the previous revision (command above), or restart the revision, or scale up if CPU or memory is saturated. The circuit breaker in callers stops a retry storm by itself. Expect `DEP_UNAVAILABLE` 503s instead of timeouts while it is open.

**Escalate:** the service owner. Sev 1: also the platform owner.

## booking-latency

**Means:** p95 of `POST /v1/appointments` is over 800 ms for 10 minutes.

**Confirm:** open a slow booking trace (query [`07_slowest_endpoints_last_hour.kql`](queries/07_slowest_endpoints_last_hour.kql) gives the slowest operation id). Is the time in the database spans (Postgres), in calls to doctor-staff or patient, or in the outbox insert? Check workbook 2, "PostgreSQL connections and CPU".

**Mitigate:** if the database is the cause, see *database-pressure*. If a dependency is the cause, look at that service. Scale appointment-service if its CPU is above 80%.

**Escalate:** the appointment service owner.

## dead-letter-messages

**Means:** messages could not be processed after `maxDeliveryCount` attempts, or failed schema validation, and were moved to the dead-letter queue.

**Confirm**
1. Workbook 4, "Dead-lettered events by type and service": which subscription?
2. Look at the message: Azure portal → Service Bus → topic → subscription → *Service Bus Explorer* → Dead-letter → Peek. Read `DeadLetterReason` and `DeadLetterErrorDescription`. Locally: `curl http://localhost:8090/topics/<topic>/subscriptions/<sub>/deadletter`.
3. Is it **one bad message** (malformed payload, unknown schema version) or a **broken consumer** (all messages failing, `event.handler_failed` logs with the same exception)?

**Mitigate:** for a broken consumer, fix it and deploy, *then* replay. For bad data, fix or discard the message. To replay, use Service Bus Explorer → "Re-send" from the dead-letter queue (Azure) or `POST /topics/<topic>/subscriptions/<sub>/deadletter/replay` (local broker). Consumers are idempotent (inbox table keyed by `event_id`), so a replay never double-applies.

**Escalate:** the owner of the consuming service.

## event-backlog

**Means:** events are taking more than 2 minutes from publish to consume on critical topics, or the active message count is over 100.

**Confirm:** workbook 4, "Active and dead-letter messages" and "Published vs consumed". Is the consumer running (replicas over 0)? Is it slow (consume spans long, database slow)? Is the outbox backed up ("Outbox backlog" panel, `EVENT_PUBLISH_FAILED` logs)?

**Mitigate:** scale the consumer service out. Fix a slow query. If one producer floods the topic, temporarily pause it by scaling it to 0 replicas, if that is clinically safe. The outbox keeps unpublished events durable, so nothing is lost.

**Escalate:** the platform owner.

## critical-lab-alert-late

**Sev 1, patient safety.** A `CriticalLabValueDetected` was not acknowledged within the target time.

**Confirm:** run [`queries/10_critical_alert_timeline.kql`](queries/10_critical_alert_timeline.kql), get the `alert_id`, then follow its trace: lab-service `lab.critical_detected` → event → notification `notification.send` → doctor UI acknowledgement. Which hop is missing?

**Mitigate:** **first call the doctor or ward directly.** Look up the alert in the lab UI as the doctor role (Critical alerts tab), or `GET /api/lab/v1/lab/critical-alerts`. Then re-send: `POST /api/notification/v1/notifications` with template `critical_lab_alert` (or re-trigger from the lab UI). Fix the failing hop afterwards.

**Escalate:** the clinical lead **and** the lab and notification service owners.

## container-instability

**Means:** more than 3 restarts or crashes in 15 minutes.

**Confirm:** `az containerapp logs show --type system` for the app. Common causes: failed readiness (database not reachable, `CONFIG_ERROR` from a missing Key Vault secret), OOM (workbook 1 memory panel), a bad image.

**Mitigate:** roll back the revision. If the cause is a Key Vault reference, check that the identity still has *Key Vault Secrets User*. If it is OOM, raise memory in `main.bicep` and redeploy.

**Escalate:** the service owner. If it affects every app, the platform owner.

## database-pressure

**Means:** Postgres CPU is over 85% or connections are over 80%, for 10 minutes.

**Confirm:** workbook 2, "PostgreSQL connections and CPU". Azure portal → Postgres → *Query Performance Insight* / `pg_stat_activity` for long-running queries:

```sql
SELECT pid, now() - query_start AS age, state, left(query, 80) FROM pg_stat_activity WHERE state <> 'idle' ORDER BY age DESC;
```

**Mitigate:** stop the runaway query (`SELECT pg_cancel_backend(<pid>);`). Lower replica counts if connection pools exhaust the server. Scale the server SKU up temporarily (`az postgres flexible-server update --sku-name Standard_B2s`).

**Escalate:** the platform owner.

## llm-throttling

**Means:** more than 10% of model calls return 429.

**Confirm:** workbook 5, "Model errors and 429 rate" by deployment. Check quota: Azure portal → Azure OpenAI → Deployments → TPM limit versus usage.

**Mitigate:** reduce parallelism (lower orchestrator or agents `--max-replicas`). Increase the deployment's TPM capacity. Agents fall back to the deterministic rule-based flow automatically when the model is unavailable, so booking keeps working. To force rules mode, clear `AOAI_ENDPOINT` on the agents app.

**Escalate:** the platform owner.

## guardrail-spike

**Means:** guardrail blocks are over 3× the daily baseline.

**Confirm:** workbook 5 or 6, "Guardrail blocks by rule". Is it one rule (`prompt_injection` from one user means an attack; `patient_scope` means someone probing other patients' data) or all rules (a bug or model drift after a change)?

**Mitigate:** for abuse, see *suspicious-access* (disable the account). After a prompt or model change, roll back the agents revision and re-run `agents/evaluation/run_eval.py`.

**Escalate:** the tech lead. For abuse, also the security contact.

## suspicious-access

**Means:** many 403/401 responses from one role or source, or clinical records read out of hours by a non-clinical role.

**Confirm:** workbook 6. Find who, which role, which records and when. Query [`05_forbidden_access_by_role.kql`](queries/05_forbidden_access_by_role.kql). The audit log is in each service database (`audit_log` table) and in traces (`audit.record`, `access.denied`). Every entry uses a pseudonymous `patient_ref`, never a name.

**Mitigate:** disable the account: `PATCH /api/identity/v1/users/<user id>` with `{"active": false}` as administrator. Tokens expire after `TOKEN_TTL_SECONDS` (15 min). To cut sessions off immediately, rotate the JWT signing key and restart identity. Review what data was returned (requests with status 200 for that user). Inform the security contact.

**Escalate:** the security contact.

## token-or-cost-budget

**Means:** daily tokens are over 80% or 100% of budget, or monthly cost is over budget.

**Confirm:** workbook 5, "Tokens and estimated cost per agent per day". Which agent? A loop (the same session repeating) or genuine load?

**Mitigate:** each agent stops calling the model after `DAILY_TOKEN_BUDGET` and falls back to rules mode, so overspend is capped. Lower `MAX_TOKENS_PER_REQUEST`, or fix the looping session.

**Escalate:** the platform owner (cost) and the tech lead.

## approval-expired

**Means:** a human approval (refund, discharge summary, prescription warning, lab explanation) expired without a decision. The orchestrator has already sent a high-priority notification to the role.

**Confirm:** query [`09_approvals_waiting.kql`](queries/09_approvals_waiting.kql). Is a whole role's queue unattended?

**Mitigate:** contact the duty person for that role. The request can be resubmitted by the patient or staff.

**Escalate:** the department manager.

---

## Incident drill: five scenarios

Run them in the deployed environment and record the results in [`../reports/incident_drill_report.md`](../reports/incident_drill_report.md). The helper `tests/resilience/inject_faults.py` performs the injections (`--base` is the gateway URL). Target: detection in 5 minutes or less (SLO 8).

| # | Fault | How to inject | Expected signal | Recovery |
|---|---|---|---|---|
| 1 | Lab service stopped | `az containerapp update -n <prefix>-lab --min-replicas 0 --max-replicas 0`, or locally `docker compose stop lab`. Then create lab orders: `inject_faults.py lab-orders --count 10` | Lab events pile up (`servicebus-backlog`), EMR → lab calls fail (`high-failure-rate`), lab turnaround rises | Restore replicas, confirm the backlog drains, check no lost events (published = consumed in workbook 4) |
| 2 | Appointment database slow | `inject_faults.py slow-db --seconds 300`: holds row locks on the slot table through a `pg_sleep` transaction (needs `PG*` env vars). Alternatively scale Postgres down | `booking-latency`, `database-cpu`/`connections`, traces with long database spans | Stop the script (it releases the lock), compare workbook 2 before and after |
| 3 | Wrong Azure OpenAI deployment for the concierge | `az containerapp update -n <prefix>-agents --set-env-vars CHAT_DEPLOYMENT=does-not-exist` | `sh.llm.errors`, agent failures, exception spike. Chat returns a friendly fallback (rules mode) | Restore the correct deployment name (new revision) |
| 4 | 20 forged or expired tokens | `inject_faults.py forged-tokens --count 20` | `auth.failed` logs, `sh.auth.failures`, `suspicious-access` alert, audit entries | Block the source; confirm every response was 401 (the script prints this) |
| 5 | Malformed event | `inject_faults.py malformed-event` (local broker), or Service Bus Explorer → send `{"bad": true}` to topic `lab-events` | Consumer `event.dead_lettered` with `EVENT_DEAD_LETTER`, message in DLQ, `dead-letter-messages` alert | Fix validation if needed, then replay valid messages from the DLQ |
