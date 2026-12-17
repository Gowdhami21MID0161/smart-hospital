"""Create the AI Search index and upload the hospital knowledge base (data/kb/*.md).

Uses exactly the same chunks (and therefore the same citations) as the local
retriever. The admin key is read at run time from the environment or from the
Azure CLI; it is never written anywhere.

    python scripts/ingest_kb.py --service <search-name> [--resource-group <rg>]
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "agents"))
from shagents.rag import load_chunks  # noqa: E402

API = "2024-07-01"
INDEX = {
    "name": "hospital-kb",
    "fields": [
        {"name": "id", "type": "Edm.String", "key": True, "filterable": True},
        {"name": "title", "type": "Edm.String", "searchable": True},
        {"name": "section", "type": "Edm.String", "searchable": True},
        {"name": "category", "type": "Edm.String", "filterable": True, "facetable": True},
        {"name": "source", "type": "Edm.String", "filterable": True},
        {"name": "content", "type": "Edm.String", "searchable": True, "analyzer": "en.microsoft"},
    ],
    "scoringProfiles": [{"name": "section-boost", "text": {"weights": {"section": 2.0, "title": 1.5}}}],
    "defaultScoringProfile": "section-boost",
}


def admin_key(service: str, rg: str | None) -> str:
    if os.environ.get("SEARCH_ADMIN_KEY"):
        return os.environ["SEARCH_ADMIN_KEY"]
    cmd = ["az", "search", "admin-key", "show", "--service-name", service, "--query", "primaryKey", "-o", "tsv"]
    if rg:
        cmd += ["--resource-group", rg]
    return subprocess.run(cmd, check=True, capture_output=True, text=True, shell=os.name == "nt").stdout.strip()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--service", required=True)
    ap.add_argument("--resource-group")
    args = ap.parse_args()
    base = f"https://{args.service}.search.windows.net"
    headers = {"api-key": admin_key(args.service, args.resource_group), "content-type": "application/json"}
    r = httpx.put(f"{base}/indexes/{INDEX['name']}?api-version={API}", headers=headers, content=json.dumps(INDEX))
    r.raise_for_status()
    chunks = load_chunks()
    docs = [{"@search.action": "mergeOrUpload", **{k: c[k] for k in ("id", "title", "section", "category", "source", "content")}}
            for c in chunks]
    r = httpx.post(f"{base}/indexes/{INDEX['name']}/docs/index?api-version={API}", headers=headers,
                   content=json.dumps({"value": docs}))
    r.raise_for_status()
    failed = [d for d in r.json()["value"] if not d["status"]]
    print(f"Indexed {len(docs) - len(failed)}/{len(docs)} chunks into {INDEX['name']}")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
