"""Thin async LLM wrapper (OpenAI-compatible API, Groq by default).

Groq + gpt-oss-120b (reasoning effort "low"): free tier, ~0.7-1.3s for our JSON replies, good
Hindi/Hinglish understanding. Anything OpenAI-compatible can be swapped in via LLM_BASE_URL/LLM_MODEL.

Groq's free tier allows 8k tokens/minute *per model*, and a voice turn is ~2k tokens, so a fast
learner can hit it. On a 429 we switch to LLM_FALLBACK_MODEL (its own budget) rather than stall.
"""
import asyncio
import json
import logging
import re

import openai
from openai import AsyncOpenAI

from .config import Settings

log = logging.getLogger(__name__)

# errors worth one retry on the same model; auth / bad request are not (rate limits: next model)
_RETRYABLE = (
    asyncio.TimeoutError,
    openai.APITimeoutError,
    openai.APIConnectionError,
    openai.InternalServerError,
)
MAX_RATE_WAIT_S = 6.0


def _retry_after(e: openai.RateLimitError) -> float:
    try:
        return float(e.response.headers.get("retry-after", 2))
    except (AttributeError, TypeError, ValueError):
        return 2.0


class LLMError(Exception):
    pass


class _RejectedJSON(Exception):
    """Groq validates json_object output server-side and answers 400 json_validate_failed when the
    model slips (gpt-oss does now and then). The rejected text is usually still recoverable."""

    def __init__(self, failed_generation: str):
        super().__init__("json_validate_failed")
        self.failed_generation = failed_generation


def _failed_generation(e: "openai.APIStatusError") -> str:
    body = e.body if isinstance(e.body, dict) else {}
    err = body.get("error", body) if isinstance(body.get("error", body), dict) else {}
    return str(err.get("failed_generation") or "")


def parse_json_loose(text: str) -> dict:
    """Models sometimes wrap JSON in ``` fences or add a sentence before it."""
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise json.JSONDecodeError("no json object found", text, 0)
    obj = json.loads(text[start : end + 1])
    if not isinstance(obj, dict):
        raise json.JSONDecodeError("expected a json object", text, 0)
    return obj


class LLMClient:
    def __init__(self, settings: Settings):
        self.s = settings
        self._client = (
            AsyncOpenAI(api_key=settings.llm_api_key, base_url=settings.llm_base_url,
                        timeout=settings.llm_timeout, max_retries=0)
            if settings.llm_api_key else None
        )

    async def _complete(self, messages: list[dict], *, json_mode: bool, temperature: float, max_tokens: int) -> str:
        if self._client is None:
            raise LLMError("No LLM API key configured (set GROQ_API_KEY)")
        models = [m for m in dict.fromkeys([self.s.llm_model, self.s.llm_fallback_model]) if m]
        last: Exception | None = None
        waited = False
        i = attempt = 0
        while i < len(models):
            model = models[i]
            kwargs = dict(model=model, messages=messages, temperature=temperature, max_tokens=max_tokens)
            if json_mode:
                kwargs["response_format"] = {"type": "json_object"}
            if "gpt-oss" in model and self.s.llm_reasoning_effort:
                kwargs["extra_body"] = {"reasoning_effort": self.s.llm_reasoning_effort}
                kwargs["max_tokens"] = max_tokens + 600  # reasoning tokens count against the limit
            try:
                resp = await asyncio.wait_for(self._client.chat.completions.create(**kwargs), timeout=self.s.llm_timeout)
                return resp.choices[0].message.content or ""
            except asyncio.CancelledError:
                raise
            except openai.RateLimitError as e:
                last = e
                wait = _retry_after(e)
                log.warning("llm %s rate limited (retry after %.1fs)", model, wait)
                i += 1
                if i == len(models) and not waited and wait <= MAX_RATE_WAIT_S:
                    waited = True  # every model is busy: one short wait, then start over
                    await asyncio.sleep(wait)
                    i = 0
            except _RETRYABLE as e:
                last = e
                attempt += 1
                log.warning("llm %s attempt %d failed: %r", model, attempt, e)
                if attempt >= 2:
                    break
                await asyncio.sleep(0.4 * attempt)
            except openai.APIStatusError as e:
                if json_mode and e.status_code == 400 and "json_validate_failed" in str(e):
                    raise _RejectedJSON(_failed_generation(e)) from e
                raise LLMError(f"LLM request rejected ({e.status_code})") from e
        raise LLMError(f"LLM unavailable: {type(last).__name__}")

    async def chat_json(self, messages: list[dict], temperature: float = 0.6, max_tokens: int = 700,
                        prose_key: str | None = None) -> dict:
        """prose_key: if the model insists on answering in plain prose, return {prose_key: text}
        instead of failing (for the tutor, a reply without analysis beats no reply)."""
        last: Exception | None = None
        json_mode = True
        for _ in range(2):  # one retry if the model returns broken JSON
            try:
                raw = await self._complete(messages, json_mode=json_mode, temperature=temperature, max_tokens=max_tokens)
            except _RejectedJSON as e:
                raw = e.failed_generation
                json_mode = False  # retry without server-side validation; parse_json_loose copes with fences etc.
                log.warning("provider rejected json, trying to recover: %.200s", raw)
            try:
                return parse_json_loose(raw)
            except json.JSONDecodeError as e:
                last = e
                log.warning("llm returned invalid json: %.200s", raw)
        prose = (raw or "").strip()
        if prose_key and prose and "{" not in prose:
            log.warning("llm answered in prose twice, using it as %s", prose_key)
            return {prose_key: prose}
        raise LLMError(f"LLM returned invalid JSON: {last}")

    async def chat_text(self, messages: list[dict], temperature: float = 0.5, max_tokens: int = 900) -> str:
        return (await self._complete(messages, json_mode=False, temperature=temperature, max_tokens=max_tokens)).strip()
