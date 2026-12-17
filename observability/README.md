# Observability: metrics, logs, traces and dashboards (local)

```powershell
docker compose -f docker-compose.yml -f docker-compose.observability.yml up -d --build
```

| Tool | URL | What you get |
|---|---|---|
| **Grafana** | http://localhost:3002 | Dashboards and traces (Explore → *Tempo (traces)*) (opens on *Platform overview*). Viewing needs no login; sign in as `admin` / `admin` (or `$GRAFANA_ADMIN_PASSWORD`) to edit. |
| **Prometheus** | http://localhost:9091 | PromQL queries, scrape targets, **Alerts** (10 rules from `alerts.yml`). |
| **Kibana** | http://localhost:5602 | Discover on the *Smart Hospital logs* data view, 6 saved searches, Dev Tools for Elasticsearch queries. |
| Elasticsearch | http://localhost:9201 | Raw index `smarthospital-logs-*`. |

## How the data flows

```
services ──OTLP──► otel-collector ──► Tempo (traces, viewed in Grafana)
                                  └─► :8889 ◄── Prometheus ◄── node-exporter (host), cAdvisor (containers)
container stdout (JSON lines) ──► Filebeat ──► Logstash ──► Elasticsearch ──► Kibana / Grafana
```

* Every service already emits OpenTelemetry (`common/shcommon/telemetry.py`). The collector turns the
  metrics into Prometheus series with `job = <service name>`.
* Logs are JSON lines with allow-listed fields only (no personal data; test T9). Logstash maps them to
  `service, level, event, error_code, user_role, trace_id, span_id, correlation_id, duration_ms`.
* In Grafana a log line's `trace_id` links to the trace (Tempo), and a trace links back to its logs.

## Grafana dashboards (folder "Smart Hospital")

| Dashboard | Shows |
|---|---|
| **Smart Hospital - Platform overview** | Services reporting, req/s, 5xx %, booking p95 vs the 800 ms SLO, outbox backlog, late critical labs, a per-service health table, latency/errors per service, slowest endpoints, auth failures, container CPU/memory/restarts, recent error logs. |
| **Smart Hospital - Clinical, events & agents** | Appointments, prescriptions, critical lab alerts, invoices, notifications, bed occupancy, OPD wait and lab turnaround, events published/consumed, outbox backlog, event latency, agent runs, guardrail blocks, approvals. |
| **Smart Hospital - Logs & traces** | Log volume by level and service, errors by code, events, roles, a searchable log stream (Lucene box), recent traces and a trace waterfall. |
| Node Exporter Full, Cadvisor exporter, Prometheus 2.0 Overview | Host, per-container and Prometheus internals (same community dashboards as the CodeGuardian project). |

The three Smart Hospital dashboards are generated: edit `grafana/build_dashboards.py`, then run
`python observability/grafana/build_dashboards.py` (Grafana reloads them within 30 s).

## Example queries

PromQL (Prometheus or Grafana → Explore):

```promql
sum by (job) (rate(http_server_duration_milliseconds_count[5m]))                              # traffic per service
histogram_quantile(0.95, sum by (le) (rate(http_server_duration_milliseconds_bucket{job="appointment-service",http_target="/v1/appointments",http_method="POST"}[15m])))  # booking p95
sum by (event_type) (increase(sh_events_published_total[1h]))                                 # events per type
sum by (rule) (increase(sh_agent_guardrail_blocks_total[1d]))                                 # guardrail blocks
```

KQL in Kibana Discover:

```
level : "ERROR"
event : "access.denied" and user_role : "receptionist"
error_code : ("DB_ERROR" or "DEP_UNAVAILABLE")
trace_id : "<paste a trace id>"
```

## Drills to try

* `docker compose stop lab` → *Services reporting* drops to 13, then the `ServiceDown` alert fires; `docker compose start lab`.
* `python tests/resilience/inject_faults.py forged-tokens --count 20` → auth-failure panels and the *Access denied* saved search.
* `python tests/resilience/inject_faults.py malformed-event` → dead-letter errors in Kibana.

Azure keeps using Application Insights, Log Analytics workbooks and Azure Monitor alerts (`monitoring/`);
this stack is the local equivalent.
