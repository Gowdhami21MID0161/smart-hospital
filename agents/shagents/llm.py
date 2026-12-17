"""Azure OpenAI client with token accounting, budgets, retries and telemetry.

Without AOAI_ENDPOINT the platform runs in 'rules' mode: agents use their
deterministic paths (the same fallback used when the model is throttled), so
every scenario and safety test runs without a model."""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import date

from shcommon.telemetry import M, span

log = logging.getLogger("sh")
MAX_TOKENS = int(os.environ.get("MAX_TOKENS_PER_REQUEST", "600"))
DAILY_BUDGET = int(os.environ.get("DAILY_TOKEN_BUDGET", "200000"))


class LLMUnavailable(Exception):
    pass


class LLM:
    def __init__(self) -> None:
        self.endpoint = os.environ.get("AOAI_ENDPOINT")
        self.deployment = os.environ.get("AOAI_DEPLOYMENT") or os.environ.get("CHAT_DEPLOYMENT", "gpt-4o-mini")
        self.client = None
        self.used: dict[tuple[str, str], int] = {}
        self.lock = threading.Lock()
        if self.endpoint:
            from openai import AzureOpenAI

            version = os.environ.get("AOAI_API_VERSION", "2024-10-21")
            key = os.environ.get("AOAI_API_KEY")
            if key:
                self.client = AzureOpenAI(azure_endpoint=self.endpoint, api_key=key, api_version=version,
                                          max_retries=2, timeout=20)
            else:  # managed identity: no secrets
                from azure.identity import DefaultAzureCredential, get_bearer_token_provider

                provider = get_bearer_token_provider(DefaultAzureCredential(),
                                                     "https://cognitiveservices.azure.com/.default")
                self.client = AzureOpenAI(azure_endpoint=self.endpoint, azure_ad_token_provider=provider,
                                          api_version=version, max_retries=2, timeout=20)

    @property
    def enabled(self) -> bool:
        return self.client is not None

    def _budget_ok(self, agent: str) -> bool:
        with self.lock:
            return self.used.get((agent, date.today().isoformat()), 0) < DAILY_BUDGET

    def chat(self, agent: str, system: str, user: str, json_mode: bool = False, temperature: float = 0.1) -> str:
        if not self.enabled:
            raise LLMUnavailable("no model configured")
        if not self._budget_ok(agent):
            M.add("sh.llm.errors", code="budget")
            raise LLMUnavailable("daily token budget reached")
        start = time.perf_counter()
        with span("llm.call", deployment=self.deployment, agent=agent) as sp:
            try:
                kwargs = {"response_format": {"type": "json_object"}} if json_mode else {}
                resp = self.client.chat.completions.create(
                    model=self.deployment, temperature=temperature, max_tokens=MAX_TOKENS,
                    messages=[{"role": "system", "content": system}, {"role": "user", "content": user}], **kwargs)
            except Exception as exc:
                code = "429" if "429" in str(exc) or "RateLimit" in type(exc).__name__ else (
                    "timeout" if "Timeout" in type(exc).__name__ else (
                        "filter" if "content_filter" in str(exc) else "error"))
                M.add("sh.llm.errors", code=code)
                log.warning("llm.error", extra={"agent": agent, "error_code": "LLM_RATE_LIMIT" if code == "429" else
                                                "LLM_TIMEOUT" if code == "timeout" else "LLM_ERROR",
                                                "deployment": self.deployment})
                raise LLMUnavailable(code) from exc
            usage = resp.usage
            tin, tout = (usage.prompt_tokens, usage.completion_tokens) if usage else (0, 0)
            sp.set_attribute("tokens_in", tin)  # no prompt text in telemetry
            sp.set_attribute("tokens_out", tout)
            sp.set_attribute("latency_ms", round((time.perf_counter() - start) * 1000))
            M.add("sh.llm.tokens", tin, deployment=self.deployment, kind="prompt", agent=agent)
            M.add("sh.llm.tokens", tout, deployment=self.deployment, kind="completion", agent=agent)
            with self.lock:
                k = (agent, date.today().isoformat())
                self.used[k] = self.used.get(k, 0) + tin + tout
            return resp.choices[0].message.content or ""

    def chat_json(self, agent: str, system: str, user: str) -> dict:
        return json.loads(self.chat(agent, system, user, json_mode=True))


_llm: LLM | None = None


def get_llm() -> LLM:
    global _llm
    if _llm is None:
        _llm = LLM()
    return _llm
