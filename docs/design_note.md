# Design note: key decisions and trade-offs

| Decision | Why | Trade-off |
|---|---|---|
| **Database per service** (10 Postgres databases; SQLite locally) | Services deploy and change independently; no shared tables. | Cross-service views need events or API calls, not joins. |
| **API gateway** (FastAPI) in front of everything | One public entry point: JWT check, rate limits, blocks internal-only routes, correlation ids. | One more hop; kept thin (no business logic). |
| **RS256 JWTs with JWKS** from the identity service | Services verify tokens offline with the public key; no shared secret. | Key rotation needs a JWKS refresh (cached). |
| **Transactional outbox + relay** | An event is written in the same transaction as the data change, so it is never lost or sent for a rolled-back change. | Events are delivered within seconds, not instantly. |
| **Idempotent consumers** (inbox table) and **dead-letter queue** | Service Bus delivers at least once; duplicates are ignored, poison messages are parked after max deliveries. | Inbox tables grow; old rows can be purged. |
| **Admission saga with compensation** | Admission spans bed, billing and EMR; if a step fails, earlier steps are undone (e.g. IPD charges deleted on cancellation). | More code paths to test (covered by service tests). |
| **Slot locks** for booking | Twenty parallel bookings of one slot: exactly one succeeds (test T1). | A unique constraint, so the losers get 409 and must pick another slot. |
| **Guardrails before the model**, output checks after | Red flags (chest pain, stroke, self-harm) escalate at once; prompt injection is refused without calling the LLM. | Rules need upkeep; covered by the 133-case agent evaluation. |
| **Rules fallback** when no Azure OpenAI is configured | The platform works (and tests run) without an LLM or quota. | Fallback answers are template-based. |
| **Human approval** for anything that reaches a patient or changes records | AI drafts (lab explanations, summaries, claims) wait for a doctor or officer. | Slower release of results; deliberate for safety. |
| **MCP tool allow-list per agent** | Each agent can only call the tools its role needs. | New tools must be registered explicitly. |
| **Telemetry privacy**: allow-listed log fields, scrubbed text, URL query redaction, patient reference as an HMAC | No names, phones or e-mails reach logs, traces or metrics (test T9). | Debugging uses ids and correlation ids, not names. |
| **OpenTelemetry everywhere** | Same code exports to Application Insights in Azure and to the local Grafana/Prometheus/Tempo/ELK stack. | Two monitoring setups to keep in step (alerts mirrored). |
| **Bicep, two-phase deploy** | Phase 1 builds the platform (registry, database, bus, monitoring); phase 2 builds images and Container Apps. | Two runs, but images can be built before apps reference them. |
| **Cost controls** | Basic/Consumption tiers, one resource group, token budget alerts, `gpt-4o-mini`. | Lower tiers limit throughput; fine for the capstone load (200 users). |
