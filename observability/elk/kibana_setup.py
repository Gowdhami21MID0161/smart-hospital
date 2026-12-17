"""One-shot Kibana setup (idempotent): data view "Smart Hospital logs" and saved searches.

Runs in the kibana-setup container (docker-compose.observability.yml) or from the host:
    python observability/elk/kibana_setup.py --kibana http://localhost:5602
"""
import argparse
import json
import time
import urllib.request

SEARCHES = {
    "errors": ("Errors and warnings", "level:(ERROR or WARNING)"),
    "audit": ("Audit trail (who accessed what)", "app.audit:true"),
    "denied": ("Access denied (403) and failed sign-ins", 'event:("access.denied" or "auth.failed" or "auth.login_failed")'),
    "guardrails": ("Agent guardrail blocks", "event:guardrail*"),
    "events": ("Event bus: dead letters and publish failures", 'error_code:("EVENT_DEAD_LETTER" or "EVENT_PUBLISH_FAILED")'),
    "critical": ("Critical lab values", "event:lab.critical*"),
}


def call(base: str, method: str, path: str, body: dict | None = None) -> dict:
    req = urllib.request.Request(base + path, method=method, data=json.dumps(body).encode() if body else None,
                                 headers={"kbn-xsrf": "true", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read() or b"{}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--kibana", default="http://kibana:5601")
    k = ap.parse_args().kibana
    for _ in range(120):
        try:
            if call(k, "GET", "/api/status").get("status", {}).get("overall", {}).get("level") == "available":
                break
        except Exception:
            pass
        print("waiting for kibana...", flush=True)
        time.sleep(5)
    call(k, "POST", "/api/data_views/data_view", {"override": True, "data_view": {
        "id": "smarthospital-logs", "name": "Smart Hospital logs", "title": "smarthospital-logs-*",
        "timeFieldName": "@timestamp"}})
    call(k, "POST", "/api/data_views/default", {"data_view_id": "smarthospital-logs", "force": True})
    print("data view: Smart Hospital logs")
    for sid, (title, query) in SEARCHES.items():
        source = {"query": {"query": query, "language": "kuery"},
                  "indexRefName": "kibanaSavedObjectMeta.searchSourceJSON.index"}
        call(k, "POST", f"/api/saved_objects/search/sh-{sid}?overwrite=true", {
            "attributes": {"title": f"Smart Hospital - {title}",
                           "columns": ["service", "level", "message", "error_code", "user_role", "trace_id"],
                           "sort": [["@timestamp", "desc"]],
                           "kibanaSavedObjectMeta": {"searchSourceJSON": json.dumps(source)}},
            "references": [{"name": "kibanaSavedObjectMeta.searchSourceJSON.index", "type": "index-pattern",
                            "id": "smarthospital-logs"}]})
        print(f"saved search: {title}")


if __name__ == "__main__":
    main()
