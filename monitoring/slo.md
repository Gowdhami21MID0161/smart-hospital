# Service level objectives (case study 7.8)

A breach of the related alert pages on-call. Burning the error budget faster than planned freezes risky releases until the budget recovers. SRE reviews the budgets weekly in workbook 1 with a 30-day time range.

| # | SLI | SLO | Window | Error budget | Where it is measured | Alert |
|---|---|---|---|---|---|---|
| 1 | Gateway availability (successful health checks from 3 regions) | 99.5% | 30 days | about 3 h 36 min | Workbook 1 tile, `AppAvailabilityResults` | `service-down` (2 of 3 locations failing) |
| 2 | Booking API requests faster than 800 ms (`POST /v1/appointments`) | 95% | 30 days | 5% of bookings | Workbook 1 tile; query `02_p95_latency_by_operation.kql` | `booking-latency` (p95 > 800 ms for 10 min) |
| 3 | Booking requests succeeding (non-5xx) | 99% | 30 days | 1% of bookings | Workbook 1 tile | `high-failure-rate` |
| 4 | Lab results delivered to EMR within 60 s of entry | 95% | 7 days | 5% of results | Workbook 4 tile | `event-backlog` |
| 5 | Critical lab alerts delivered to a doctor within 1 minute | 99% | 7 days | 1 in 100 alerts | Workbook 3 tile; query `10_critical_alert_timeline.kql` | `critical-lab-alert-late` (Sev 1, every occurrence) |
| 6 | Events processed without dead-lettering | 99.9% | 7 days | 1 in 1,000 events | Workbook 4 tile | `dead-letter-messages`, `servicebus-deadletter` |
| 7 | Agent requests completed without system error | 97% | 7 days | 3% of runs | Workbook 5 tile | `high-failure-rate` (orchestrator), `llm-throttling` |
| 8 | Time to detect a simulated incident | 5 min or less | per drill | — | `reports/incident_drill_report.md` | every drill scenario |

The thinking behind these targets:
* **Delivery versus acknowledgement.** SLO 5 is about *delivery*: the doctor's urgent notification is sent within 1 minute. That path is an in-process outbox → `CriticalLabValueDetected` → notification. Separately, the lab watchdog raises `CRITICAL_ALERT_LATE` when no doctor *acknowledges* within `CRITICAL_ACK_SECONDS` (300 s by default). Every late acknowledgement pages someone regardless of the budget, because one missed critical potassium is a patient-safety event.
* **800 ms** comes straight from the case study. The local stack measures well under it (see `reports/test_report.md`), which leaves headroom for Postgres and Service Bus round-trips in Azure.
* **Agent SLOs count system failures only.** A guardrail block, a refusal to diagnose, or a request waiting for human approval is correct behaviour, not an error.
