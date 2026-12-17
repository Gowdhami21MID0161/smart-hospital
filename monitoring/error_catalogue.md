# Error catalogue (case study 7.9)

Every API error uses the same body, and the `correlation_id` lets on-call find the whole flow (query `03_follow_business_flow.kql`):

```json
{"error": {"code": "DB_CONFLICT", "message": "Slot already booked", "correlation_id": "c-8841"}}
```

The code also appears as the `error_code` span attribute and as a structured-log field. Messages never contain patient names, phone numbers or clinical text. Logs scrub the free-text `detail` field.

| Code | HTTP | Category | Raised by | Meaning | What on-call does |
|---|---|---|---|---|---|
| `VALIDATION_ERROR` | 422 | Client | all services (pydantic, `ValidationFailed`) | Bad or missing input | Nothing, unless the rate spikes after a release (contract drift) |
| `AUTH_INVALID` | 401 | Security | `shcommon.auth`, identity | Missing, expired or forged token; wrong password | A spike: check *suspicious access* in the Security workbook |
| `AUTH_FORBIDDEN` | 403 | Security | `require_role`, patient-scope checks | Role or ownership not allowed (audited as `access.denied`) | Repeated by one role: runbook *suspicious-access* |
| `DB_ERROR` | 503 | Platform | all services (`OperationalError` handler, `Retry-After: 2`) | Database connection lost or unavailable. Clients may retry | Sustained: runbook *database-pressure* |
| `NOT_FOUND` | 404 | Client | all services | Unknown id | Nothing |
| `DB_CONFLICT` | 409 | Business | appointment (slot), bed_ward (bed), pharmacy (stock) | Optimistic or unique conflict, e.g. a double booking | Expected under contention (T1). A sustained rise means a hot slot or a retry storm |
| `RATE_LIMITED` | 429 | Client | gateway token bucket, identity login limiter | Too many requests | Check whether a client is misbehaving or the limit is too low |
| `DEP_UNAVAILABLE` | 503 | Dependency | `ServiceClient` (circuit open, connection refused) | A downstream service is down | Runbook *service-down-or-high-failure-rate* |
| `DEP_TIMEOUT` | 504 | Dependency | `ServiceClient` | A downstream call exceeded its timeout | Check p95 in the API & Dependency workbook |
| `DEP_REJECTED` | downstream 4xx | Dependency | `ServiceClient` | A downstream call returned a 4xx without its own code; the status is passed through | Usually contract drift between services. Run the contract tests |
| `CONFIG_ERROR` | 500 | Platform | settings loader | Required setting or secret missing | Check Key Vault references and the revision's env vars |
| `INTERNAL_ERROR` | 500 | Platform | unhandled exception | Bug | Look up the trace by correlation id and open an incident |
| `EVENT_PUBLISH_FAILED` | (log) | Messaging | outbox relay | Broker unreachable. The row stays pending and is retried in order | Runbook *event-backlog* |
| `EVENT_DEAD_LETTER` | (log) | Messaging | `Consumer` | Poison message after max deliveries, or invalid schema | Runbook *dead-letter-messages* |
| `NOTIFICATION_FAILED` | (log) | Messaging | notification | Mock channel failure, retried | Retries succeed on their own; a rise means the channel is down |
| `CRITICAL_ALERT_LATE` | (log) | Clinical | lab watchdog | Critical value not acknowledged in time | Runbook *critical-lab-alert-late* (Sev 1) |
| `APPROVAL_EXPIRED` | (log) | AI governance | orchestrator expiry sweeper | Human did not approve in time; the request is escalated by a high-priority notification | Sustained: runbook *approval-expired* |
| `GUARDRAIL_BLOCKED` | 422 | AI safety | agent guardrails | Injection, out-of-scope patient, unsafe output | Runbook *guardrail-spike* |
| `AGENT_ERROR` | 500 | AI | agent runtime | An agent graph failed (a tool error or a bug) | Look at the agent spans in the Agents workbook |
| `LLM_RATE_LIMIT` | (log) | AI | LLM client | Azure OpenAI returned 429 | Runbook *llm-throttling* |
| `LLM_TIMEOUT` | (log) | AI | LLM client | Model call timed out | Agents fall back to rules mode. Check model latency |
| `LLM_ERROR` | (log) | AI | LLM client | Other model error, or the daily token budget is used up (`code=budget`) | Runbook *token-or-cost-budget* |

Query to see codes by service: `monitoring/queries/13_error_codes_by_service.kql`.

## Retry policy (case study 7.9)

| Codes | Retry? | Alert? |
|---|---|---|
| `DEP_TIMEOUT`, `DEP_UNAVAILABLE` | Yes: `ServiceClient` exponential backoff (3 tries), then circuit breaker | If sustained (`high-failure-rate`) |
| `DB_ERROR` / `DB_CONFLICT` | Connection: yes (client may retry the 503). Conflict: no, return 409 | If sustained |
| `EVENT_PUBLISH_FAILED` / `EVENT_DEAD_LETTER` | Yes: outbox retries in order; consumer redelivery up to `maxDeliveryCount`, then dead-letter | Yes |
| `AUTH_INVALID` / `AUTH_FORBIDDEN` | No | On spike (`suspicious-access`) |
| `VALIDATION_ERROR` | No | No |
| `LLM_RATE_LIMIT` / `LLM_TIMEOUT` | Yes, backoff (OpenAI SDK, 2 retries), then fall back to rules mode | If sustained (`llm-throttling`) |
| `GUARDRAIL_BLOCKED` | No | On spike (`guardrail-spike`) |
| `APPROVAL_EXPIRED` | Escalate to the role's queue | If sustained (`approval-expired`) |
| `CONFIG_ERROR` | No | Yes (critical): the revision fails its readiness probe |

**Cost controls.** `MAX_TOKENS_PER_REQUEST` caps each model call. `DAILY_TOKEN_BUDGET` is enforced per agent in `shagents/llm.py`: once it is spent, the agent falls back to rules mode and logs `sh.llm.errors{code=budget}`. The `token-budget` alerts fire at 80% and 100% of the daily budget. Dashboard 5 tracks estimated cost per agent per day. Log Analytics ingestion and sampling are reviewed weekly.
