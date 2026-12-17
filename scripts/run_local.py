"""Run the whole platform locally WITHOUT Docker (SQLite per service, local
broker). Useful for development on any OS.

    python scripts/run_local.py            # start everything, Ctrl+C to stop
    python scripts/run_local.py --fresh    # wipe local data first
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / ".localdata"
PY = sys.executable

SERVICES = [("broker", 8090), ("identity", 8001), ("patient", 8002), ("doctor_staff", 8003), ("appointment", 8004),
            ("emr", 8005), ("lab", 8006), ("pharmacy", 8007), ("billing", 8008), ("bed_ward", 8009),
            ("notification", 8010), ("mcp", 8200), ("concierge", 8111), ("triage", 8112), ("clinical_docs", 8113),
            ("lab_results", 8114), ("pharmacy_safety", 8115), ("billing_insurance", 8116), ("operations", 8117),
            ("orchestrator", 8100), ("gateway", 8088)]
AGENTS = {"concierge", "triage", "clinical_docs", "lab_results", "pharmacy_safety", "billing_insurance", "operations"}


def command(name: str, port: int) -> tuple[list[str], Path, dict]:
    env = {"PYTHONPATH": os.pathsep.join([str(ROOT / "common"), str(ROOT / "agents")])}
    if name == "broker":
        return [PY, "-m", "uvicorn", "main:app", "--port", str(port)], ROOT / "broker", env
    if name == "gateway":
        return [PY, "-m", "uvicorn", "main:app", "--port", str(port)], ROOT / "gateway", env
    if name == "mcp":
        return [PY, "-m", "uvicorn", "mcp_servers.main:app", "--port", str(port)], ROOT / "agents", env
    if name == "orchestrator":
        env["DATABASE_URL"] = f"sqlite:///{(DATA / 'orchestrator.db').as_posix()}"
        return [PY, "-m", "uvicorn", "orchestrator.main:app", "--port", str(port)], ROOT / "agents", env
    if name in AGENTS:
        env["AGENT_NAME"] = name
        env["AGENT_PUBLIC_URL"] = f"http://127.0.0.1:{port}"
        return [PY, "-m", "uvicorn", "shagents.service:app", "--port", str(port)], ROOT / "agents", env
    env["DATABASE_URL"] = f"sqlite:///{(DATA / f'{name}.db').as_posix()}"
    env["INVOICE_PDF_DIR"] = str(DATA / "invoices")
    env["PYTHONPATH"] += os.pathsep + str(ROOT / "services" / name)
    return [PY, "-m", "uvicorn", "app.main:app", "--port", str(port)], ROOT / "services" / name, env


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fresh", action="store_true")
    ap.add_argument("--only", nargs="*")
    ap.add_argument("--reload", action="store_true", help="restart a process when its code changes")
    args = ap.parse_args()
    if args.fresh and DATA.exists():
        shutil.rmtree(DATA)
    (DATA / "logs").mkdir(parents=True, exist_ok=True)
    base_env = os.environ | {"EVENT_BUS": "local", "BROKER_URL": "http://127.0.0.1:8090",
                             "CRITICAL_ACK_SECONDS": os.environ.get("CRITICAL_ACK_SECONDS", "300"),
                             "PYTHONUNBUFFERED": "1"}
    procs = []
    for name, port in SERVICES:
        if args.only and name not in args.only:
            continue
        cmd, cwd, env = command(name, port)
        if args.reload:
            cmd += ["--reload", "--reload-dir", str(cwd), "--reload-dir", str(ROOT / "common"),
                    "--reload-dir", str(ROOT / "agents")]
        log = open(DATA / "logs" / f"{name}.log", "a", encoding="utf-8")
        p = subprocess.Popen(cmd, cwd=cwd, env=base_env | env, stdout=log, stderr=subprocess.STDOUT)
        procs.append((name, port, p))
        if name in ("broker", "identity"):
            time.sleep(2.5)
    print("Waiting for health checks...")
    deadline = time.time() + 60
    pending = {n: port for n, port, _ in procs}
    while pending and time.time() < deadline:
        for n, port in list(pending.items()):
            try:
                if httpx.get(f"http://127.0.0.1:{port}/health", timeout=1).status_code == 200:
                    pending.pop(n)
            except Exception:
                pass
        time.sleep(1)
    for n, port, p in procs:
        state = "DOWN (see .localdata/logs)" if n in pending else "up"
        print(f"  {n:<18} http://127.0.0.1:{port:<6} {state}")
    print("\nWeb UI and API gateway: http://127.0.0.1:8088   (Ctrl+C to stop)")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        for _, _, p in procs:
            p.terminate()
        for _, _, p in procs:
            try:
                p.wait(timeout=5)
            except Exception:
                p.kill()


if __name__ == "__main__":
    main()
