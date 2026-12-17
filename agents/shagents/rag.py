"""RAG retrieval with source citations.

* SEARCH_ENDPOINT set -> Azure AI Search (keyword, or hybrid when the index has vectors)
* otherwise           -> local keyword retriever over data/kb/*.md (same chunks, same citations)"""
from __future__ import annotations

import logging
import math
import os
import re
import time
from collections import Counter
from pathlib import Path

import httpx

from shcommon.telemetry import span

log = logging.getLogger("sh")
KB_DIR = Path(os.environ.get("KB_DIR", Path(__file__).resolve().parents[2] / "data" / "kb"))
_WORD = re.compile(r"[a-z0-9]+")
STOP = set("the a an and or of to in on for is are be with at by from as it this that your you can what when how do i my "
           "me we our there their please about which who will".split())


def _stem(w: str) -> str:
    """Very light suffix stripping so 'parking'/'park' and 'visits'/'visit' match (no extra dependency)."""
    for suf in ("ing", "ed", "es", "s"):
        if len(w) > len(suf) + 3 and w.endswith(suf):
            return w[: -len(suf)]
    return w


def tokens(text: str) -> list[str]:
    return [_stem(w) for w in _WORD.findall(text.lower()) if w not in STOP]


def load_chunks(kb_dir: Path = KB_DIR) -> list[dict]:
    chunks = []
    for f in sorted(kb_dir.glob("*.md")):
        raw = f.read_text(encoding="utf-8")
        meta, body = {}, raw
        if raw.startswith("---"):
            _, fm, body = raw.split("---", 2)
            for line in fm.strip().splitlines():
                k, _, v = line.partition(":")
                meta[k.strip()] = v.strip()
        for sec in re.split(r"\n## ", "\n" + body):
            sec = sec.strip()
            if not sec:
                continue
            heading, _, text = sec.partition("\n")
            chunks.append({"id": f"{f.stem}-{len(chunks)}", "title": meta.get("title", f.stem), "section": heading.strip(),
                           "category": meta.get("category", "general"), "source": f"kb/{f.name}#{heading.strip()}",
                           "content": text.strip()})
    return chunks


class LocalRetriever:
    def __init__(self) -> None:
        self.chunks = load_chunks()
        self.docs = [Counter(tokens(c["section"] + " " + c["section"] + " " + c["content"])) for c in self.chunks]
        n = len(self.docs)
        df = Counter(t for d in self.docs for t in d)
        self.idf = {t: math.log(1 + (n - v + 0.5) / (v + 0.5)) for t, v in df.items()}
        self.avg = sum(sum(d.values()) for d in self.docs) / max(n, 1)

    def search(self, query: str, k: int = 3, category: str | None = None) -> list[dict]:
        q = tokens(query)
        scored = []
        for c, d in zip(self.chunks, self.docs):
            if category and c["category"] != category:
                continue
            dl = sum(d.values())
            score = sum(self.idf.get(t, 0) * d[t] * 2.2 / (d[t] + 1.2 * (0.25 + 0.75 * dl / self.avg)) for t in q if t in d)
            if score > 0:
                scored.append((score, c))
        scored.sort(key=lambda x: -x[0])
        return [c | {"score": round(s, 3)} for s, c in scored[:k]]


class AzureSearchRetriever:  # pragma: no cover - needs Azure
    def __init__(self) -> None:
        self.endpoint = os.environ["SEARCH_ENDPOINT"].rstrip("/")
        self.index = os.environ.get("SEARCH_INDEX", "hospital-kb")
        self.key = os.environ.get("SEARCH_API_KEY")

    def _headers(self) -> dict:
        if self.key:
            return {"api-key": self.key}
        from azure.identity import DefaultAzureCredential

        tok = DefaultAzureCredential().get_token("https://search.azure.com/.default").token
        return {"Authorization": f"Bearer {tok}"}

    def search(self, query: str, k: int = 3, category: str | None = None) -> list[dict]:
        body = {"search": query, "top": k, "select": "id,title,section,category,source,content"}
        if category:
            body["filter"] = f"category eq '{category}'"
        r = httpx.post(f"{self.endpoint}/indexes/{self.index}/docs/search?api-version=2024-07-01", json=body,
                       headers=self._headers(), timeout=5.0)
        r.raise_for_status()
        return [d | {"score": d.get("@search.score")} for d in r.json()["value"]]


_retriever = None


def retriever():
    global _retriever
    if _retriever is None:
        _retriever = AzureSearchRetriever() if os.environ.get("SEARCH_ENDPOINT") else LocalRetriever()
    return _retriever


def retrieve(query: str, k: int = 3, category: str | None = None) -> list[dict]:
    start = time.perf_counter()
    with span("rag.retrieve", index=os.environ.get("SEARCH_INDEX", "local-kb"), k=k, category=category) as sp:
        try:
            hits = retriever().search(query, k, category)
        except Exception:
            log.exception("rag.retrieve_failed", extra={"error_code": "DEP_UNAVAILABLE"})
            hits = []
        sp.set_attribute("hits", len(hits))
        sp.set_attribute("latency_ms", round((time.perf_counter() - start) * 1000, 1))
        return hits
