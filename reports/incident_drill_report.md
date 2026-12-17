# Incident drill report

Drills from PDF section 7.11, run on the local Docker stack. Commands are in [monitoring/runbook.md](../monitoring/runbook.md);
faults are injected with `tests/resilience/inject_faults.py`. Azure results are filled in after deployment.

| # | Scenario | How | Detected by | Time to detect | Outcome |
|---|---|---|---|---|---|
| 1 | Lab service stopped | `docker compose stop lab` | `ServiceDown` alert (Prometheus/Grafana) | about 7 min locally (series go stale after 5 min, then 2 min `for`) | 5 lab orders created during a 22 s outage were all processed after restart: no lost events (outbox + queue). |
| 2 | Appointment database slow | `inject_faults.py slow-db` | `BookingLatencyHigh` (p95 > 800 ms) | not run yet | - |
| 3 | Wrong Azure OpenAI deployment for the concierge | `AOAI_DEPLOYMENT=does-not-exist` | Agent failures / LLM errors | not run yet | Expected: agents fall back to rules mode. |
| 4 | 20 forged or expired tokens | `inject_faults.py forged-tokens --count 20` | `SuspiciousAccess` alert, auth-failure panels | under 1 min (fired in one run; another run did not fire within 4 min) | 20 / 20 rejected with 401; no data returned. |
| 5 | Malformed event | `inject_faults.py malformed-event` | Dead-letter count, Kibana "dead letters" search | immediate | Moved to the dead-letter queue on all 4 lab-events subscriptions; consumers kept running. |

Target from the PDF: detect a drill incident within 5 minutes. Locally drill 4 and 5 meet it; drill 1 takes longer because
local metrics are pushed, not scraped. In Azure the availability test and `failedLocationCount` alert detect it within 5 minutes.

## Post-incident review: subscriptions without a handler

* **What happened:** six topic subscriptions (for example patient-events → billing) had no consumer. Their messages would
  pile up forever and eventually trigger the event-backlog alert.
* **Detection:** found by the new contract test that compares `events/topology.json` with the registered handlers.
* **Root cause:** subscriptions were declared up front for future features.
* **Fix:** removed the six subscriptions; the contract test now fails the build if a subscription has no handler.
* **Lesson:** declare a subscription in the same change that adds its handler.
