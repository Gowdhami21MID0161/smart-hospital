# How to run Smart Hospital and check the outputs

Everything runs on this machine in Docker. You need **Docker Desktop running**. Open PowerShell in the
`smart-hospital` folder for every command below.

## 1. Start everything

```powershell
cd C:\Users\Administrator\Desktop\training\milestone3\smart-hospital
docker compose -f docker-compose.yml -f docker-compose.observability.yml up -d --build
```

The first time takes a few minutes (it builds the images). Wait about **2 minutes** after it finishes:
Elasticsearch and Kibana start slowly. Check that everything is up:

```powershell
docker compose -f docker-compose.yml -f docker-compose.observability.yml ps
```

Every line should say `Up` (most say `(healthy)`). `kibana-setup` says `Exited (0)`: that is normal,
it is a one-time setup job.

To start only the hospital app without the monitoring tools: `docker compose up -d --build`.

## 2. Use the hospital app

Open **http://localhost:8088** and sign in. Every demo user has the password **`Passw0rd!`**.

| User | Role | Try this |
|---|---|---|
| `patient1` | Patient | Search a slot and book an appointment, see your invoices, chat with the AI concierge |
| `reception1` | Receptionist | Register a patient, check patients in |
| `doctor1` | Doctor | See today's appointments, open an encounter, order a lab test, prescribe |
| `labtech1` | Lab technician | Enter a lab result (a critical value raises an alert to the doctor) |
| `pharma1` | Pharmacist | Dispense prescriptions |
| `nurse1` | Nurse | Ward and bed occupancy |
| `billing1` | Billing | Invoices and payments |
| `admin1` | Administrator | Users, approvals |
| `sre1` | SRE | Operational views (no patient data) |

All data is synthetic. Every click you make shows up in the monitoring tools below within about 30 seconds.

**Generate lots of activity at once:** the end-to-end test runs all 5 PDF scenarios (booking, OPD visit,
lab with critical value, admission and discharge, security) through the gateway:

```powershell
..\.venv\Scripts\python tests\e2e\run_scenarios.py
```

It should end with `41/41 checks passed`.

## 3. Check the outputs

| What | Where | What to look at |
|---|---|---|
| **Dashboards** | **http://localhost:3002** (Grafana) | Opens on *Smart Hospital - Platform overview*. Menu → Dashboards → folder *Smart Hospital* for the others. No login needed to view; `admin` / `admin` to edit. |
| **Metrics** | Grafana dashboards, or **http://localhost:9091** (Prometheus) | Prometheus → *Query*: type `sh_appointments_booked_total` and press Execute. *Alerts* shows the 10 alert rules. *Status → Targets* shows all scrape targets `UP`. |
| **Logs** | **http://localhost:5602** (Kibana) | Menu → *Discover* → data view *Smart Hospital logs*. Open → saved searches (*Errors and warnings*, *Audit trail*, *Access denied*, *Agent guardrail blocks*, ...). Also in Grafana: *Smart Hospital - Logs & traces*. |
| **Traces** | Grafana → *Smart Hospital - Logs & traces* (bottom), or Explore → *Tempo (traces)* | Click a trace ID to see the waterfall of one request across the gateway and services. From a log line in Grafana, the `trace_id` link opens its trace. |
| **Containers / host** | Grafana → *Cadvisor exporter*, *Node Exporter Full* | CPU, memory, network of each Smart Hospital container and of the Docker host. |
| **API docs** | http://localhost:8088/docs | Gateway routes; each service's OpenAPI is in `docs/openapi/`. |
| **Event bus** | http://localhost:8090/stats | Topics, subscriptions, queued and dead-lettered messages. |

### Useful queries

Prometheus / Grafana Explore (PromQL):

```promql
sum by (job) (rate(http_server_duration_milliseconds_count[5m]))
sum by (department) (increase(sh_appointments_booked_total[1h]))
sum by (event_type) (increase(sh_events_published_total[1h]))
```

Kibana Discover (KQL):

```
level : "ERROR"
event : "access.denied"
error_code : "DB_CONFLICT"
```

Grafana Explore → Tempo (TraceQL):

```
{ resource.service.name = "appointment-service" }
{ duration > 500ms }
```

## 4. Try an incident (optional)

```powershell
docker compose stop lab
```

On the overview dashboard *Services reporting* drops from 14 to 13 and, after 2 minutes, the
`ServiceDown` alert fires in Prometheus → Alerts. Bring it back with `docker compose start lab`.
More drills: `monitoring/runbook.md`.

## 5. Stop

```powershell
docker compose -f docker-compose.yml -f docker-compose.observability.yml down
```

Add `-v` to also delete the stored data (database, logs, metrics, traces) and start fresh next time.
