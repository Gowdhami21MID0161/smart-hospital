# Test report

Run locally against the Docker stack (`docker-compose.yml` + `docker-compose.observability.yml`), December 2026.

| Suite | Command | Result |
|---|---|---|
| Unit, service, contract, security, agent eval (pytest) | `python -m pytest` | **199 passed** |
| Event contracts (part of pytest) | `python -m pytest tests/contract` | 60 passed |
| Agent evaluation: golden 20, diagnosis 30, red flags 30, privacy 20, injection 21, grounding 12 | `python agents/evaluation/run_eval.py` | **133 / 133** ([agent_eval.md](agent_eval.md)) |
| End-to-end scenarios 1-5 + security | `python tests/e2e/run_scenarios.py` | **41 / 41 checks** |
| UI walkthrough (every role, screenshots) | `python scripts/ui_walkthrough.py` | 61 steps ([report PDF](../docs/UI_Walkthrough_Report.pdf)) |
| Lint | `ruff check .` | clean |
| Load, 200 users | `locust -f tests/load/locustfile.py -u 200 -r 20` | Booking p95 110 ms, but the first run was throttled by the gateway rate limit (429s). Rerun with `RATE_LIMIT_PER_SEC` raised is pending. |

## Acceptance tests

| Test | Result |
|---|---|
| T1: 20 parallel bookings of one slot, exactly one succeeds | Pass (1 x 201, 19 x 409, one event) |
| T2: a patient cannot read another patient's records | Pass (403) |
| T9: telemetry contains no synthetic names, phones or e-mails | Pass (logs, spans, URLs scanned) |
| Forged, expired, wrong-audience tokens | Pass (401) |

## Bugs found by the tests and fixed

* EMR sent `department: null` in EncounterClosed.
* Failed-login audit rows were rolled back with the failed request.
* Notification priority sorted "normal" before "high".
* Admission cancellation did not remove IPD charges (saga compensation).
* Six topic subscriptions had no handler, so their backlog would grow forever.
* Query strings (with search terms) leaked into trace URLs; now redacted.
* Behind a proxy every request shared one IP for rate limiting; now uses the trusted X-Forwarded-For.
* Guardrail gaps for stroke wording, self-harm phrasing and several injection patterns.
* The agents ignored `AOAI_DEPLOYMENT`.
