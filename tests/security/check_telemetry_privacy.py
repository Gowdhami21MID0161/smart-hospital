"""Acceptance test T9: telemetry contains no synthetic patient names or contact details.

    python tests/security/check_telemetry_privacy.py                    # in-process probe + local log files
    python tests/security/check_telemetry_privacy.py --docker           # + docker compose logs
    python tests/security/check_telemetry_privacy.py --app-insights <app-id>   # + Application Insights (az login)

1. In-process probe: drives the Patient Service with a distinctive synthetic identity and checks every log
   line and span (see telemetry_probe.py).
2. Log scan: searches .localdata/logs/*.log (run_local) and, with --docker, `docker compose logs`, for the
   seeded synthetic names, phones and e-mails.
3. Optional: runs the privacy KQL (monitoring/queries/12_telemetry_privacy_probe.kql) against Application Insights.
Exit code 1 on any finding.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))

# synthetic identities seeded by services/patient (seed) and scripts/generate_synthetic_data.py
SEEDED = ["Asha Verma", "Ravi Iyer", "Verma", "+91-90000-01001", "+91-90000-01002", "asha@example.test",
          "ravi@example.test"]
PATTERNS = [re.compile(r"\+91-\d{5}-\d{5}"), re.compile(r"[\w.]+@example\.test")]


def _extra_names() -> list[str]:
    f = ROOT / "data" / "synthetic" / "patients.json"
    if not f.exists():
        return []
    return [f"{p['first_name']} {p['last_name']}" for p in json.loads(f.read_text(encoding="utf-8"))]


def scan_text(source: str, text: str, needles: list[str]) -> list[str]:
    out = []
    for i, line in enumerate(text.splitlines(), 1):
        for n in needles:
            if n in line:
                out.append(f"{source}:{i}: contains {n!r}")
        for p in PATTERNS:
            m = p.search(line)
            if m:
                out.append(f"{source}:{i}: contact pattern {m.group(0)!r}")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--docker", action="store_true", help="also scan docker compose logs")
    ap.add_argument("--logs", default=str(ROOT / ".localdata" / "logs"))
    ap.add_argument("--app-insights", default="", help="Application Insights app id to query (az CLI)")
    a = ap.parse_args()

    from telemetry_probe import run_probe

    findings: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        r = run_probe(tmp)
    print(f"[probe] {r['requests']} requests, {len(r['logs'])} log lines, {len(r['spans'])} spans checked")
    findings += r["findings"]

    needles = SEEDED + _extra_names()
    log_dir = Path(a.logs)
    files = sorted(log_dir.glob("*.log")) if log_dir.exists() else []
    for f in files:
        findings += scan_text(str(f.relative_to(ROOT)), f.read_text(encoding="utf-8", errors="ignore"), needles)
    print(f"[logs] {len(files)} local log files scanned")

    if a.docker:
        out = subprocess.run(["docker", "compose", "logs", "--no-color"], cwd=ROOT, capture_output=True,
                             text=True, encoding="utf-8", errors="ignore")
        findings += scan_text("docker", out.stdout, needles)
        print(f"[docker] {len(out.stdout.splitlines())} lines scanned")

    if a.app_insights:
        kql = (ROOT / "monitoring" / "queries" / "12_telemetry_privacy_probe.kql").read_text().split("\n", 1)[1]
        kql = kql.replace("AppTraces", "traces").replace("AppRequests", "requests") \
                 .replace("AppDependencies", "dependencies").replace("AppExceptions", "exceptions") \
                 .replace("Properties", "customDimensions").replace("TimeGenerated", "timestamp") \
                 .replace("Message", "message").replace(" Name,", " name,").replace(" Url)", " url)")
        res = subprocess.run(["az", "monitor", "app-insights", "query", "--app", a.app_insights,
                              "--analytics-query", kql, "-o", "json"], capture_output=True, text=True)
        rows = json.loads(res.stdout or "{}").get("tables", [{}])[0].get("rows", []) if res.returncode == 0 else None
        if rows is None:
            findings.append(f"[app-insights] query failed: {res.stderr.strip()[:200]}")
        else:
            findings += [f"[app-insights] row: {str(row)[:160]}" for row in rows]
            print(f"[app-insights] {len(rows)} matching rows")

    if findings:
        print("T9 FAILED: personal data found in telemetry")
        print("\n".join(findings[:50]))
        return 1
    print("T9 PASSED: no synthetic names or contact details in telemetry")
    return 0


if __name__ == "__main__":
    sys.exit(main())
