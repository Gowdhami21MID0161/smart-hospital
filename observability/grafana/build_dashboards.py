"""Generate the Smart Hospital Grafana dashboards (observability/grafana/dashboards/smarthospital-*.json).

    python observability/grafana/build_dashboards.py

Data sources (provisioning/datasources/datasources.yml): Prometheus (uid prometheus), Elasticsearch
(uid elasticsearch, index smarthospital-logs-*), Tempo (uid tempo). Every service pushes OTLP to the
collector; Prometheus labels each series with job = <service name>.
"""
import json
from pathlib import Path

OUT = Path(__file__).parent / "dashboards"
PROM = {"type": "prometheus", "uid": "prometheus"}
ES = {"type": "elasticsearch", "uid": "elasticsearch"}
TEMPO = {"type": "tempo", "uid": "tempo"}

# services report HTTP metrics in ms (older semconv); the gateway in seconds (new semconv)
REQ = 'http_server_duration_milliseconds_count{job=~"$service"}'
REQ_GW = 'http_server_request_duration_seconds_count{job=~"$service"}'
RATE = (f"sum by (job) (rate({REQ}[$__rate_interval])) or "
        f"sum by (job) (rate({REQ_GW}[$__rate_interval]))")
ERR = (f'(sum by (job) (rate(http_server_duration_milliseconds_count{{job=~"$service",http_status_code=~"5.."}}[$__rate_interval])) or '
       f'sum by (job) (rate(http_server_request_duration_seconds_count{{job=~"$service",http_response_status_code=~"5.."}}[$__rate_interval])))'
       f" / ({RATE}) * 100")
P95 = ('histogram_quantile(0.95, sum by (job, le) (rate(http_server_duration_milliseconds_bucket{job=~"$service"}[$__rate_interval]))) or '
       '1000 * histogram_quantile(0.95, sum by (job, le) (rate(http_server_request_duration_seconds_bucket{job=~"$service"}[$__rate_interval])))')
CONTAINER = 'container_label_com_docker_compose_service'

_id = 0


def pid() -> int:
    global _id
    _id += 1
    return _id


def tgt(expr: str, legend: str = "", instant: bool = False, fmt: str = "time_series") -> dict:
    return {"refId": chr(64 + pid() % 26 + 1), "datasource": PROM, "expr": expr, "legendFormat": legend,
            "instant": instant, "range": not instant, "format": fmt}


def row(title: str, y: int) -> dict:
    return {"id": pid(), "type": "row", "title": title, "collapsed": False, "panels": [],
            "gridPos": {"x": 0, "y": y, "w": 24, "h": 1}}


def stat(title, expr, x, y, w=4, h=4, unit="short", desc="", steps=None, decimals=None, color_mode="background",
         text=None):
    steps = steps or [{"color": "blue", "value": None}]
    p = {"id": pid(), "type": "stat", "title": title, "description": desc, "datasource": PROM,
         "gridPos": {"x": x, "y": y, "w": w, "h": h}, "targets": [tgt(expr, instant=True)],
         "fieldConfig": {"defaults": {"unit": unit, "thresholds": {"mode": "absolute", "steps": steps},
                                      "color": {"mode": "thresholds"}, "noValue": "0"}, "overrides": []},
         "options": {"colorMode": color_mode, "graphMode": "area", "justifyMode": "center", "textMode": "value",
                     "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False}}}
    if decimals is not None:
        p["fieldConfig"]["defaults"]["decimals"] = decimals
    if text:
        p["fieldConfig"]["defaults"]["mappings"] = text
    return p


def ts(title, targets, x, y, w=12, h=8, unit="short", desc="", stack=False, thresholds=None, draw="line",
       datasource=PROM):
    custom = {"drawStyle": draw, "lineWidth": 2, "fillOpacity": 18 if not stack else 60, "gradientMode": "opacity",
              "showPoints": "never", "spanNulls": True, "stacking": {"mode": "normal" if stack else "none"}}
    defaults = {"unit": unit, "custom": custom, "color": {"mode": "palette-classic"}}
    if thresholds:
        custom["thresholdsStyle"] = {"mode": "line+area"}
        defaults["thresholds"] = {"mode": "absolute", "steps": thresholds}
    return {"id": pid(), "type": "timeseries", "title": title, "description": desc, "datasource": datasource,
            "gridPos": {"x": x, "y": y, "w": w, "h": h}, "targets": targets,
            "fieldConfig": {"defaults": defaults, "overrides": []},
            "options": {"legend": {"displayMode": "table", "placement": "right", "calcs": ["mean", "max"]},
                        "tooltip": {"mode": "multi", "sort": "desc"}}}


def bar(title, expr, x, y, w=8, h=8, unit="short", desc="", legend="{{job}}", steps=None):
    return {"id": pid(), "type": "bargauge", "title": title, "description": desc, "datasource": PROM,
            "gridPos": {"x": x, "y": y, "w": w, "h": h}, "targets": [tgt(expr, legend, instant=True)],
            "fieldConfig": {"defaults": {"unit": unit, "color": {"mode": "continuous-BlYlRd"} if not steps else
                                         {"mode": "thresholds"},
                                         "thresholds": {"mode": "absolute",
                                                        "steps": steps or [{"color": "green", "value": None}]}},
                            "overrides": []},
            "options": {"orientation": "horizontal", "displayMode": "gradient", "showUnfilled": True,
                        "valueMode": "color", "namePlacement": "left",
                        "reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False}}}


def service_table(x, y, w=24, h=10) -> dict:
    """One row per service: traffic, errors, p95 - the 'is everything healthy' view."""
    w15 = lambda e: e.replace("$__rate_interval", "15m")  # noqa: E731 - steadier than the panel interval
    queries = [w15(RATE), f"({w15(ERR)}) or ({w15(RATE)}) * 0", f"({w15(P95)}) >= 0"]
    targets = []
    for expr in queries:
        t = tgt(expr, instant=True, fmt="table")
        targets.append(t)
    return {"id": pid(), "type": "table", "title": "Service health (now)",
            "description": "Every service, merged from three instant queries. Red = error rate > 5 % or p95 > 800 ms.",
            "datasource": PROM, "gridPos": {"x": x, "y": y, "w": w, "h": h}, "targets": targets,
            "transformations": [{"id": "merge", "options": {}},
                                {"id": "organize", "options": {
                                    "excludeByName": {"Time": True},
                                    "renameByName": {"job": "Service", "Value #" + targets[0]["refId"]: "Requests / s",
                                                     "Value #" + targets[1]["refId"]: "Error rate",
                                                     "Value #" + targets[2]["refId"]: "p95 latency"}}}],
            "fieldConfig": {"defaults": {"custom": {"align": "center", "cellOptions": {"type": "auto"}}},
                            "overrides": [
                                {"matcher": {"id": "byName", "options": "Service"},
                                 "properties": [{"id": "custom.align", "value": "left"},
                                                {"id": "links", "value": [{"title": "Traces for ${__value.raw}",
                                                 "url": "/d/smarthospital-logs-traces?var-service=${__value.raw}&${__url_time_range}"}]}]},
                                {"matcher": {"id": "byName", "options": "Requests / s"},
                                 "properties": [{"id": "unit", "value": "reqps"}, {"id": "decimals", "value": 2}]},
                                {"matcher": {"id": "byName", "options": "Error rate"},
                                 "properties": [{"id": "unit", "value": "percent"}, {"id": "decimals", "value": 1},
                                                {"id": "custom.cellOptions", "value": {"type": "color-background", "mode": "gradient"}},
                                                {"id": "thresholds", "value": {"mode": "absolute", "steps": [
                                                    {"color": "green", "value": None}, {"color": "orange", "value": 1},
                                                    {"color": "red", "value": 5}]}}]},
                                {"matcher": {"id": "byName", "options": "p95 latency"},
                                 "properties": [{"id": "unit", "value": "ms"}, {"id": "decimals", "value": 0},
                                                {"id": "custom.cellOptions", "value": {"type": "color-background", "mode": "gradient"}},
                                                {"id": "thresholds", "value": {"mode": "absolute", "steps": [
                                                    {"color": "green", "value": None}, {"color": "orange", "value": 400},
                                                    {"color": "red", "value": 800}]}}]}]},
            "options": {"showHeader": True, "cellHeight": "sm", "sortBy": [{"displayName": "Requests / s", "desc": True}]}}


def es_logs(title, query, x, y, w=24, h=12) -> dict:
    return {"id": pid(), "type": "logs", "title": title, "datasource": ES,
            "gridPos": {"x": x, "y": y, "w": w, "h": h},
            "targets": [{"refId": "A", "datasource": ES, "query": query, "metrics": [{"type": "logs", "id": "1"}],
                         "bucketAggs": [], "timeField": "@timestamp"}],
            "options": {"showTime": True, "wrapLogMessage": True, "enableLogDetails": True, "sortOrder": "Descending",
                        "dedupStrategy": "none", "prettifyLogMessage": False}}


def es_count(title, query, group, x, y, w=12, h=8, kind="timeseries", stack=True) -> dict:
    bucket = [{"type": "terms", "field": group, "id": "3",
               "settings": {"size": "15", "order": "desc", "orderBy": "_count", "min_doc_count": "1"}}] if group else []
    target = {"refId": "A", "datasource": ES, "query": query, "metrics": [{"type": "count", "id": "1"}],
              "timeField": "@timestamp"}
    if kind == "timeseries":
        target["bucketAggs"] = bucket + [{"type": "date_histogram", "field": "@timestamp", "id": "2",
                                          "settings": {"interval": "auto"}}]
        p = ts(title, [target], x, y, w, h, stack=stack, draw="bars", datasource=ES)
        p["fieldConfig"]["defaults"]["custom"]["fillOpacity"] = 80
        return p
    target["bucketAggs"] = bucket
    return {"id": pid(), "type": kind, "title": title, "datasource": ES, "gridPos": {"x": x, "y": y, "w": w, "h": h},
            "targets": [target], "fieldConfig": {"defaults": {"color": {"mode": "palette-classic"}}, "overrides": []},
            "options": {"reduceOptions": {"calcs": ["sum"], "values": True}, "orientation": "horizontal",
                        "displayMode": "gradient", "legend": {"displayMode": "table", "placement": "right"},
                        "pieType": "donut"}}


def dashboard(uid, title, panels, desc, variables, tags, refresh="30s", time="now-1h") -> dict:
    links = [{"title": "Smart Hospital", "type": "dashboards", "tags": ["smarthospital"], "asDropdown": True,
              "includeVars": True, "keepTime": True},
             {"title": "Kibana", "type": "link", "url": "http://localhost:5602/app/discover", "targetBlank": True,
              "icon": "external link"},
             {"title": "Traces (Explore)", "type": "link", "url": "/explore?left=%7B%22datasource%22:%22tempo%22%7D",
              "icon": "external link"},
             {"title": "Prometheus", "type": "link", "url": "http://localhost:9091/query", "targetBlank": True,
              "icon": "external link"},
             {"title": "Web app", "type": "link", "url": "http://localhost:8088", "targetBlank": True,
              "icon": "external link"}]
    return {"uid": uid, "title": title, "description": desc, "tags": ["smarthospital"] + tags, "timezone": "browser",
            "editable": True, "graphTooltip": 1, "refresh": refresh, "schemaVersion": 41, "version": 1,
            "time": {"from": time, "to": "now"}, "links": links, "panels": panels,
            "templating": {"list": variables}, "annotations": {"list": [
                {"builtIn": 1, "datasource": {"type": "grafana", "uid": "-- Grafana --"}, "enable": True,
                 "hide": True, "iconColor": "rgba(0, 211, 255, 1)", "name": "Annotations & Alerts", "type": "dashboard"}]}}


SERVICE_VAR = {"name": "service", "label": "Service", "type": "query", "datasource": PROM, "refresh": 2,
               "query": {"query": 'label_values({__name__=~"http_server_duration_milliseconds_count|http_server_request_duration_seconds_count"}, job)',
                         "refId": "svc"},
               "includeAll": True, "multi": True, "allValue": ".*", "sort": 1,
               "current": {"selected": True, "text": ["All"], "value": ["$__all"]}}


def overview() -> dict:
    p, y = [], 0
    p.append(row("Platform at a glance", y))
    y += 1
    p += [
        stat("Services reporting", 'count(count by (job) ({__name__=~"http_server_duration_milliseconds_count|http_server_request_duration_seconds_count"}))',
             0, y, desc="Services that pushed telemetry in the last 5 minutes (expected 14). A stopped service drops out.",
             steps=[{"color": "red", "value": None}, {"color": "orange", "value": 12}, {"color": "green", "value": 14}]),
        stat("Requests / s", f"sum({RATE.split(' or ')[0].replace('sum by (job) ', '')})", 4, y, unit="reqps", decimals=2,
             steps=[{"color": "blue", "value": None}]),
        stat("Error rate (5xx)", 'sum(rate(http_server_duration_milliseconds_count{http_status_code=~"5.."}[5m])) / sum(rate(http_server_duration_milliseconds_count[5m])) * 100',
             8, y, unit="percent", decimals=2, desc="SLO: < 1 % over 30 days; alert at 5 %.",
             steps=[{"color": "green", "value": None}, {"color": "orange", "value": 1}, {"color": "red", "value": 5}]),
        stat("Booking p95", 'histogram_quantile(0.95, sum by (le) (rate(http_server_duration_milliseconds_bucket{job="appointment-service",http_method="POST",http_target="/v1/appointments"}[15m])))',
             12, y, unit="ms", decimals=0, desc="POST /v1/appointments, 15 min window. SLO: p95 < 800 ms.",
             steps=[{"color": "green", "value": None}, {"color": "orange", "value": 500}, {"color": "red", "value": 800}]),
        stat("Outbox backlog", "sum(sh_events_outbox_pending)", 16, y,
             desc="Domain events written but not yet published by the relay. Should drain to 0.",
             steps=[{"color": "green", "value": None}, {"color": "orange", "value": 20}, {"color": "red", "value": 100}]),
        stat("Critical labs late", 'sum(increase(sh_lab_critical_alerts_total{status="late"}[24h]))', 20, y,
             desc="Critical lab values not acknowledged within the SLO (1 minute) in the last 24 h.",
             steps=[{"color": "green", "value": None}, {"color": "red", "value": 1}]),
    ]
    y += 4
    p.append(service_table(0, y, h=9))
    y += 9
    p.append(row("Traffic, errors and latency", y))
    y += 1
    p += [ts("Requests per service", [tgt(RATE, "{{job}}")], 0, y, unit="reqps", stack=True),
          ts("p95 latency per service", [tgt(P95, "{{job}}")], 12, y, unit="ms",
             thresholds=[{"color": "transparent", "value": None}, {"color": "red", "value": 800}])]
    y += 8
    p += [ts("Error rate per service (5xx)", [tgt(ERR, "{{job}}")], 0, y, unit="percent",
             thresholds=[{"color": "transparent", "value": None}, {"color": "red", "value": 5}]),
          ts("Responses by status code", [
              tgt('sum by (http_status_code) (rate(http_server_duration_milliseconds_count{job=~"$service"}[$__rate_interval]))', "{{http_status_code}}")],
             12, y, unit="reqps", stack=True)]
    y += 8
    p.append(bar("Slowest endpoints (p95, top 10)",
                 'topk(10, histogram_quantile(0.95, sum by (job, http_method, http_target, le) (rate(http_server_duration_milliseconds_bucket{job=~"$service",http_target!~"/health|/ready|/metrics"}[30m]))))',
                 0, y, w=12, h=9, unit="ms", legend="{{http_method}} {{http_target}} ({{job}})",
                 steps=[{"color": "green", "value": None}, {"color": "orange", "value": 400}, {"color": "red", "value": 800}]))
    p.append(bar("Auth failures and access denials (1 h)", "sum by (job, reason) (increase(sh_auth_failures_total[1h]))",
                 12, y, w=12, h=9, legend="{{job}} - {{reason}}",
                 steps=[{"color": "green", "value": None}, {"color": "orange", "value": 5}, {"color": "red", "value": 10}]))
    y += 9
    p.append(row("Containers (cAdvisor)", y))
    y += 1
    p += [ts("Container CPU", [tgt(f'sum by ({CONTAINER}) (rate(container_cpu_usage_seconds_total{{{CONTAINER}!=""}}[$__rate_interval]))',
                                   f"{{{{{CONTAINER}}}}}")], 0, y, unit="percentunit"),
          ts("Container memory (working set)", [tgt(f'sum by ({CONTAINER}) (container_memory_working_set_bytes{{{CONTAINER}!=""}})',
                                                    f"{{{{{CONTAINER}}}}}")], 12, y, unit="bytes")]
    y += 8
    p += [bar("Container restarts (last 1 h)", f'sum by ({CONTAINER}) (changes(container_start_time_seconds{{{CONTAINER}!=""}}[1h]))',
              0, y, w=12, h=8, legend=f"{{{{{CONTAINER}}}}}",
              steps=[{"color": "green", "value": None}, {"color": "orange", "value": 1}, {"color": "red", "value": 3}]),
          ts("Container network received", [tgt(f'sum by ({CONTAINER}) (rate(container_network_receive_bytes_total{{{CONTAINER}!=""}}[$__rate_interval]))',
                                                f"{{{{{CONTAINER}}}}}")], 12, y, unit="Bps")]
    y += 8
    p.append(row("Recent errors (Elasticsearch)", y))
    y += 1
    p.append(es_logs("Errors and warnings - click a line, then the trace_id link to open the trace",
                     "level:(ERROR OR WARNING)", 0, y, h=10))
    return dashboard("smarthospital-overview", "Smart Hospital - Platform overview", p,
                     "Health of the 10 microservices, gateway, agents and MCP: traffic, errors, latency, containers.",
                     [SERVICE_VAR], ["overview"])


def clinical() -> dict:
    p, y = [], 0
    p.append(row("Clinical operations", y))
    y += 1
    p += [
        stat("Appointments booked", "sum(increase(sh_appointments_booked_total[$__range]))", 0, y, decimals=0),
        stat("Prescriptions issued", "sum(increase(sh_prescriptions_issued_total[$__range]))", 4, y, decimals=0),
        stat("Critical lab alerts", "sum(increase(sh_lab_critical_alerts_total[$__range]))", 8, y, decimals=0,
             steps=[{"color": "blue", "value": None}, {"color": "orange", "value": 1}]),
        stat("Invoices generated", "sum(increase(sh_invoices_generated_total[$__range]))", 12, y, decimals=0),
        stat("Notifications sent", 'sum(increase(sh_notifications_sent_total{status="sent"}[$__range]))', 16, y, decimals=0),
        stat("Bed occupancy", "avg(sh_beds_occupancy_ratio) * 100", 20, y, unit="percent", decimals=0,
             steps=[{"color": "green", "value": None}, {"color": "orange", "value": 85}, {"color": "red", "value": 95}]),
    ]
    y += 4
    p += [ts("Appointments booked by department", [tgt("sum by (department) (increase(sh_appointments_booked_total[$__rate_interval]))", "{{department}}")],
             0, y, w=8, stack=True, draw="bars"),
          ts("OPD wait p95 (check-in to consult)", [tgt("histogram_quantile(0.95, sum by (le) (rate(sh_opd_wait_ms_milliseconds_bucket[$__rate_interval])))", "p95"),
                                                     tgt("histogram_quantile(0.5, sum by (le) (rate(sh_opd_wait_ms_milliseconds_bucket[$__rate_interval])))", "median")],
             8, y, w=8, unit="ms"),
          ts("Lab turnaround p95 (order to result)", [tgt("histogram_quantile(0.95, sum by (le) (rate(sh_lab_turnaround_ms_milliseconds_bucket[$__rate_interval])))", "p95")],
             16, y, w=8, unit="ms")]
    y += 8
    p += [bar("Ward occupancy", "sh_beds_occupancy_ratio", 0, y, w=8, unit="percentunit", legend="{{ward}}",
              steps=[{"color": "green", "value": None}, {"color": "orange", "value": 0.85}, {"color": "red", "value": 0.95}]),
          bar("Critical lab alerts by status", "sum by (status) (increase(sh_lab_critical_alerts_total[$__range]))", 8, y, w=8,
              legend="{{status}}", steps=[{"color": "blue", "value": None}]),
          bar("Notifications by template and status", "sum by (template, status) (increase(sh_notifications_sent_total[$__range]))",
              16, y, w=8, legend="{{template}} ({{status}})", steps=[{"color": "purple", "value": None}])]
    y += 8
    p.append(row("Event-driven messaging (outbox, bus, consumers)", y))
    y += 1
    p += [ts("Events published by type", [tgt("sum by (event_type) (rate(sh_events_published_total[$__rate_interval])) * 60", "{{event_type}}")],
             0, y, unit="short", stack=True, desc="Events per minute leaving the outbox relays."),
          ts("Events consumed by service", [tgt("sum by (job) (rate(sh_events_consumed_total[$__rate_interval])) * 60", "{{job}}")],
             12, y, unit="short", stack=True, desc="Events per minute handled by subscribers (idempotent consumers).")]
    y += 8
    p += [ts("Outbox backlog per service", [tgt("sum by (service) (sh_events_outbox_pending)", "{{service}}")], 0, y,
             thresholds=[{"color": "transparent", "value": None}, {"color": "red", "value": 100}]),
          ts("End-to-end event latency p95 (publish to handled)",
             [tgt("histogram_quantile(0.95, sum by (event_type, le) (rate(sh_events_latency_ms_milliseconds_bucket[$__rate_interval])))", "{{event_type}}")],
             12, y, unit="ms", thresholds=[{"color": "transparent", "value": None}, {"color": "red", "value": 120000}])]
    y += 8
    p.append(row("AI agents and orchestrator", y))
    y += 1
    p += [
        stat("Agent runs", "sum(increase(sh_agent_runs_total[$__range]))", 0, y, decimals=0),
        stat("Agent failures", 'sum(increase(sh_agent_runs_total{status!~"ok|success|completed"}[$__range]))', 4, y, decimals=0,
             steps=[{"color": "green", "value": None}, {"color": "red", "value": 1}]),
        stat("Guardrail blocks", "sum(increase(sh_agent_guardrail_blocks_total[$__range]))", 8, y, decimals=0,
             steps=[{"color": "green", "value": None}, {"color": "orange", "value": 1}]),
        stat("Approvals requested", "sum(increase(sh_agent_approvals_total[$__range]))", 12, y, decimals=0),
        stat("Agent p95 duration", "histogram_quantile(0.95, sum by (le) (rate(sh_agent_duration_ms_milliseconds_bucket[$__range])))",
             16, y, unit="ms", decimals=0),
        stat("Approval wait p95", "histogram_quantile(0.95, sum by (le) (rate(sh_agent_approval_wait_ms_milliseconds_bucket[$__range])))",
             20, y, unit="ms", decimals=0),
    ]
    y += 4
    p += [ts("Agent runs by agent and status", [tgt("sum by (agent, status) (increase(sh_agent_runs_total[$__rate_interval]))", "{{agent}} - {{status}}")],
             0, y, w=8, stack=True, draw="bars"),
          bar("Guardrail blocks by rule", "sum by (rule) (increase(sh_agent_guardrail_blocks_total[$__range]))", 8, y, w=8,
              legend="{{rule}}", steps=[{"color": "orange", "value": None}]),
          ts("Agent duration p95 by agent", [tgt("histogram_quantile(0.95, sum by (agent, le) (rate(sh_agent_duration_ms_milliseconds_bucket[$__rate_interval])))", "{{agent}}")],
             16, y, w=8, unit="ms")]
    return dashboard("smarthospital-clinical", "Smart Hospital - Clinical, events & agents", p,
                     "Business KPIs (appointments, labs, beds, billing, notifications), the event bus and the AI agents.",
                     [], ["clinical", "events", "agents"], time="now-6h")


def logs_traces() -> dict:
    p, y = [], 0
    q = "service:${service:lucene} AND (${q:raw})"
    p.append(row("Logs (Filebeat -> Logstash -> Elasticsearch)", y))
    y += 1
    p += [es_count("Log lines by level", q, "level.keyword", 0, y, w=12),
          es_count("Log lines by service", q, "service.keyword", 12, y, w=12, kind="bargauge")]
    y += 8
    p += [es_count("Errors by error code", f"({q}) AND _exists_:error_code", "error_code.keyword", 0, y, w=8, kind="piechart"),
          es_count("Events logged (top 15)", q, "event.keyword", 8, y, w=8, kind="bargauge"),
          es_count("Requests by user role", f"({q}) AND _exists_:user_role", "user_role.keyword", 16, y, w=8, kind="piechart")]
    y += 8
    p.append(es_logs("Log lines - expand a line and use the trace_id link to jump to its trace", q, 0, y, h=14))
    y += 14
    p.append(row("Traces (OpenTelemetry -> Tempo)", y))
    y += 1
    p.append({"id": pid(), "type": "table", "title": "Recent traces - click a Trace ID to open the waterfall",
              "datasource": TEMPO, "gridPos": {"x": 0, "y": y, "w": 24, "h": 12},
              "targets": [{"refId": "A", "datasource": TEMPO, "queryType": "traceql", "limit": 50, "tableType": "traces",
                           "query": '{resource.service.name=~"${trace_service:regex}"}'}],
              "fieldConfig": {"defaults": {"custom": {"align": "auto"}}, "overrides": [
                  {"matcher": {"id": "byName", "options": "Trace ID"}, "properties": [{"id": "links", "value": [
                      {"title": "Open trace", "url": "", "internal": {"datasourceUid": "tempo", "datasourceName": "Tempo (traces)",
                                                                       "query": {"query": "${__value.raw}", "queryType": "traceql"}}}]}]},
                  {"matcher": {"id": "byName", "options": "Duration"}, "properties": [
                      {"id": "custom.cellOptions", "value": {"type": "color-background", "mode": "gradient"}},
                      {"id": "thresholds", "value": {"mode": "absolute", "steps": [
                          {"color": "green", "value": None}, {"color": "orange", "value": 400}, {"color": "red", "value": 800}]}}]}]},
              "options": {"showHeader": True, "cellHeight": "sm"}})
    y += 12
    p.append({"id": pid(), "type": "traces", "title": "Trace waterfall (paste or pick a trace id in the 'Trace ID' box above)",
              "datasource": TEMPO, "gridPos": {"x": 0, "y": y, "w": 24, "h": 16},
              "targets": [{"refId": "A", "datasource": TEMPO, "queryType": "traceql", "query": "${trace_id}"}]})
    variables = [
        {"name": "service", "label": "Log service", "type": "custom", "includeAll": True, "multi": True, "allValue": "*",
         "query": ",".join(["api-gateway", "identity-service", "patient-service", "doctor-staff-service", "appointment-service",
                            "emr-service", "lab-service", "pharmacy-service", "bed-ward-service", "billing-service",
                            "notification-service", "agents", "orchestrator-agent", "mcp-servers", "broker"]),
         "current": {"selected": True, "text": ["All"], "value": ["$__all"]}},
        {"name": "q", "label": "Lucene search", "type": "textbox", "query": "*",
         "current": {"text": "*", "value": "*"}, "options": [{"selected": True, "text": "*", "value": "*"}]},
        {"name": "trace_service", "label": "Trace service", "type": "custom", "includeAll": True, "multi": True,
         "allValue": ".*",
         "query": "api-gateway,appointment-service,patient-service,emr-service,lab-service,pharmacy-service,bed-ward-service,billing-service,notification-service,identity-service,doctor-staff-service,orchestrator-agent,agents,mcp-servers",
         "current": {"selected": True, "text": ["All"], "value": ["$__all"]}},
        {"name": "trace_id", "label": "Trace ID", "type": "textbox", "query": "",
         "current": {"text": "", "value": ""}},
    ]
    return dashboard("smarthospital-logs-traces", "Smart Hospital - Logs & traces", p,
                     "Search the structured logs (Elasticsearch) and the distributed traces (Tempo). No personal data is logged.",
                     variables, ["logs", "traces"], refresh="1m", time="now-1h")


if __name__ == "__main__":
    for d in (overview(), clinical(), logs_traces()):
        path = OUT / f"{d['uid']}.json"
        path.write_text(json.dumps(d, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {path.name}: {len(d['panels'])} panels")
