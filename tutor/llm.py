"""Thin async LLM wrapper over the OpenAI chat API (any OpenAI-compatible endpoint works).

Default: OpenAI gpt-5.4-mini with reasoning off - ~1.5s for our JSON replies, good Hindi/Hinglish,
well under a cent per turn. Without OPENAI_API_KEY it runs on Groq's free gpt-oss-120b instead.

Routes are tried in order: main model -> fallback model -> Groq (if the main provider is not Groq
and GROQ_API_KEY is set). So a rate limit, an outage or running out of OpenAI credit degrades to
the next route instead of leaving the learner without a reply.
"""
import asyncio
import json
import logging
import os
import re

import openai
from openai import AsyncOpenAI

from .config import LLM_PROVIDERS, Settings

log = logging.getLogger(__name__)

# errors worth one retry on the same model; auth / bad request are not (rate limits: next model)
_RETRYABLE = (
    asyncio.TimeoutError,
    openai.APITimeoutError,
    openai.APIConnectionError,
    openai.InternalServerError,
)
MAX_RATE_WAIT_S = 6.0
TURN_ATTEMPT_TIMEOUT_S = 7.0  # a live turn normally takes ~1.5-2s; past this, the next route is quicker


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


def reasoning_effort(model: str, override: str = "") -> str | None:
    """None for models that don't reason. Otherwise the lightest effort the model accepts:
    a voice turn can't afford seconds of thinking."""
    m = model.lower()
    if "gpt-oss" in m:
        return override or "low"
    if m.startswith("gpt-5"):
        if override:
            return override
        return "none" if re.match(r"gpt-5\.\d", m) else "minimal"  # gpt-5.1+ can switch reasoning off
    if re.match(r"o\d", m):
        return override or "low"
    return None


class LLMClient:
    def __init__(self, settings: Settings):
        self.s = settings
        self._routes: list[tuple[str, AsyncOpenAI, str]] = []  # (provider, client, model)

        def client(key: str, url: str) -> AsyncOpenAI:
            return AsyncOpenAI(api_key=key, base_url=url, timeout=settings.llm_timeout, max_retries=0)

        if settings.llm_api_key:
            main = client(settings.llm_api_key, settings.llm_base_url)
            for model in dict.fromkeys([settings.llm_model, settings.llm_fallback_model]):
                if model:
                    self._routes.append((settings.llm_provider, main, model))
        custom = bool(os.getenv("LLM_BASE_URL"))
        if settings.groq_api_key and (settings.llm_provider != "groq" or not settings.llm_api_key) and not custom:
            url, model, _ = LLM_PROVIDERS["groq"]
            self._routes.append(("groq", client(settings.groq_api_key, url), model))

    @property
    def ready(self) -> bool:
        return bool(self._routes)

    async def _complete(self, messages: list[dict], *, json_mode: bool, temperature: float, max_tokens: int,
                        timeout: float | None = None) -> str:
        if not self._routes:
            raise LLMError("No LLM API key configured (set OPENAI_API_KEY or GROQ_API_KEY)")
        last: Exception | None = None
        waited = False
        i = attempt = 0
        while i < len(self._routes):
            provider, client, model = self._routes[i]
            kwargs = dict(model=model, messages=messages, temperature=temperature, max_completion_tokens=max_tokens)
            if json_mode:
                kwargs["response_format"] = {"type": "json_object"}
            effort = reasoning_effort(model, self.s.llm_reasoning_effort)
            if effort:
                kwargs["extra_body"] = {"reasoning_effort": effort}
                if effort != "none":
                    kwargs["max_completion_tokens"] = max_tokens + 600  # reasoning tokens count against the limit
            try:
                resp = await asyncio.wait_for(client.chat.completions.create(**kwargs), timeout=timeout or self.s.llm_timeout)
                if i:
                    log.info("llm answered via fallback %s/%s", provider, model)
                return resp.choices[0].message.content or ""
            except asyncio.CancelledError:
                raise
            except openai.RateLimitError as e:
                # also covers OpenAI's insufficient_quota (credit used up): waiting won't help there
                last = e
                wait = _retry_after(e)
                quota = "insufficient_quota" in str(e)
                log.warning("llm %s/%s %s", provider, model, "out of credit" if quota else f"rate limited ({wait:.1f}s)")
                i, attempt = i + 1, 0
                if i == len(self._routes) and not waited and not quota and wait <= MAX_RATE_WAIT_S:
                    waited = True  # every route is busy: one short wait, then start over
                    await asyncio.sleep(wait)
                    i = 0
            except _RETRYABLE as e:
                last = e
                attempt += 1
                log.warning("llm %s/%s attempt %d failed: %r", provider, model, attempt, e)
                if attempt >= 2:
                    i, attempt = i + 1, 0  # this route is struggling, try the next one
                elif timeout and isinstance(e, asyncio.TimeoutError) and i + 1 < len(self._routes):
                    i, attempt = i + 1, 0  # live turn: don't sit through a second slow attempt
                else:
                    await asyncio.sleep(0.4)
            except (openai.AuthenticationError, openai.PermissionDeniedError, openai.NotFoundError) as e:
                last = e  # bad key / model not offered to this key: another route may still work
                log.warning("llm %s/%s unusable (%s)", provider, model, e.status_code)
                i, attempt = i + 1, 0
            except openai.APIStatusError as e:
                if json_mode and e.status_code == 400 and "json_validate_failed" in str(e):
                    raise _RejectedJSON(_failed_generation(e)) from e
                raise LLMError(f"LLM request rejected ({e.status_code})") from e
        raise LLMError(f"LLM unavailable: {type(last).__name__}")

    async def chat_json(self, messages: list[dict], temperature: float = 0.6, max_tokens: int = 700,
                        prose_key: str | None = None, live: bool = False) -> dict:
        """prose_key: if the model insists on answering in plain prose, return {prose_key: text}
        instead of failing (for the tutor, a reply without analysis beats no reply).
        live: a learner is waiting - cap each attempt so a stalled request moves on to the next route."""
        last: Exception | None = None
        json_mode = True
        for _ in range(2):  # one retry if the model returns broken JSON
            try:
                raw = await self._complete(messages, json_mode=json_mode, temperature=temperature, max_tokens=max_tokens,
                                          timeout=TURN_ATTEMPT_TIMEOUT_S if live else None)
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
