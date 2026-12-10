"""Async LLM client over the OpenAI chat API (any OpenAI-compatible endpoint works).

Live turns are *streamed*: tokens flow into jsonstream.FieldStream and TTS starts on the first
complete sentence while the model is still writing. The end-of-session summary uses the plain
request/response path.

Routes are tried in order: main model -> fallback model -> Groq (when the main provider isn't Groq
and GROQ_API_KEY is set). A rate limit, an outage, a bad key, running out of OpenAI credit or a stalled
first token moves on to the next route instead of leaving the learner without a reply. Once tokens
are flowing we stay on that route (the learner may already be hearing the answer).

Latency details that matter from India (~250 ms RTT to the US):
  * connections are kept alive for 2 minutes and pinged while a session is open (warm()), so a turn
    doesn't pay a fresh TLS handshake (measured: ~0.5-1 s);
  * the system prompt is a static prefix (prompts.SYSTEM_PROMPT) so OpenAI's prompt cache can hit,
    and `prompt_cache_key` keeps those requests on the same cache.
"""
import asyncio
import json
import logging
import os
import re
import time
from collections.abc import AsyncIterator

import httpx
import openai
from openai import AsyncOpenAI, DefaultAsyncHttpxClient

from .config import LLM_PROVIDERS, Settings

log = logging.getLogger(__name__)

# errors worth one retry on the same model; auth / bad request are not (rate limits: next model)
_RETRYABLE = (
    asyncio.TimeoutError,
    openai.APITimeoutError,
    openai.APIConnectionError,
    openai.InternalServerError,
)
_SKIP_ROUTE = (openai.AuthenticationError, openai.PermissionDeniedError, openai.NotFoundError)
MAX_RATE_WAIT_S = 6.0
KEEPALIVE = httpx.Limits(max_connections=100, max_keepalive_connections=20, keepalive_expiry=120)
PROMPT_CACHE_KEY = "asha-tutor-v2"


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
        self._no_tier = False  # set if the account refuses the configured service tier

        def client(key: str, url: str) -> AsyncOpenAI:
            return AsyncOpenAI(api_key=key, base_url=url, timeout=settings.llm_timeout, max_retries=0,
                               http_client=DefaultAsyncHttpxClient(limits=KEEPALIVE))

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

    def _kwargs(self, provider: str, model: str, messages: list[dict], json_mode: bool, temperature: float,
                max_tokens: int, live: bool = False) -> dict:
        kwargs = dict(model=model, messages=messages, temperature=temperature, max_completion_tokens=max_tokens)
        if live and provider == "openai" and self.s.llm_service_tier and not self._no_tier:
            kwargs["service_tier"] = self.s.llm_service_tier  # "priority": measured ~0.25 s faster first token
        extra: dict = {}
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        effort = reasoning_effort(model, self.s.llm_reasoning_effort)
        if effort:
            extra["reasoning_effort"] = effort
            if effort != "none":
                kwargs["max_completion_tokens"] = max_tokens + 600  # reasoning tokens count against the limit
        if provider == "openai":
            extra["prompt_cache_key"] = PROMPT_CACHE_KEY
        if extra:
            kwargs["extra_body"] = extra
        return kwargs

    async def warm(self) -> None:
        """Open / keep open the TLS connection to each provider (a metadata call, no tokens)."""
        seen = set()
        jobs = []
        for _, client, model in self._routes:
            if id(client) not in seen:
                seen.add(id(client))
                jobs.append(client.models.retrieve(model))
        for r in await asyncio.gather(*jobs, return_exceptions=True):
            # a 404 still warmed the connection (Groq can't look up "openai/gpt-oss-120b": the slash
            # gets URL-encoded), so only real connection problems are worth a log line
            if isinstance(r, Exception) and getattr(r, "status_code", None) != 404:
                log.info("llm warm-up failed: %r", r)

    # ------------------------------------------------------------------ route walking
    async def _walk(self, attempt_fn, *, json_mode: bool):
        """Run attempt_fn(provider, client, model) over the routes until one succeeds."""
        if not self._routes:
            raise LLMError("No LLM API key configured (set OPENAI_API_KEY or GROQ_API_KEY)")
        last: Exception | None = None
        waited = False
        i = attempt = 0
        while i < len(self._routes):
            provider, client, model = self._routes[i]
            try:
                result = await attempt_fn(provider, client, model)
                if i:
                    log.info("llm answered via fallback %s/%s", provider, model)
                return result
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
                if attempt >= 2 or isinstance(e, asyncio.TimeoutError):
                    i, attempt = i + 1, 0  # stalled or struggling: the next route is quicker than waiting again
                else:
                    await asyncio.sleep(0.3)
            except _SKIP_ROUTE as e:
                last = e  # bad key / model not offered to this key: another route may still work
                log.warning("llm %s/%s unusable (%s)", provider, model, e.status_code)
                i, attempt = i + 1, 0
            except openai.APIStatusError as e:
                if json_mode and e.status_code == 400 and "json_validate_failed" in str(e):
                    raise _RejectedJSON(_failed_generation(e)) from e
                if e.status_code == 400 and "service_tier" in str(e) and not self._no_tier:
                    log.warning("service tier %r refused, continuing without it", self.s.llm_service_tier)
                    self._no_tier = True
                    continue
                raise LLMError(f"LLM request rejected ({e.status_code})") from e
        raise LLMError(f"LLM unavailable: {type(last).__name__}")

    # ------------------------------------------------------------------ streaming (live turns)
    async def stream(self, messages: list[dict], *, temperature: float = 0.6, max_tokens: int = 700,
                     json_mode: bool = True, stats: dict | None = None) -> AsyncIterator[str]:
        """Yields text deltas. `stats` gets route/model, first_token_ms and total_ms."""
        t0 = time.perf_counter()

        async def open_route(provider, client, model):
            kwargs = self._kwargs(provider, model, messages, json_mode, temperature, max_tokens, live=True)
            # the whole "until the first token" phase is bounded, so a stalled request moves on
            async with asyncio.timeout(self.s.llm_first_token_timeout):
                stream = await client.chat.completions.create(stream=True, **kwargs)
                it = stream.__aiter__()
                try:
                    while True:
                        chunk = await anext(it)
                        delta = chunk.choices[0].delta.content if chunk.choices else None
                        if delta:
                            return provider, model, stream, it, delta
                except StopAsyncIteration:
                    await stream.close()
                    return provider, model, stream, None, ""
                except BaseException:
                    await stream.close()
                    raise

        provider, model, stream, it, first = await self._walk(open_route, json_mode=json_mode)
        if stats is not None:
            stats.update(provider=provider, model=model, first_token_ms=int((time.perf_counter() - t0) * 1000))
        try:
            if first:
                yield first
            if it is None:
                return
            # no asyncio.timeout around a yield (it would fire inside the consumer); a stalled stream is
            # bounded by the HTTP client's per-read timeout instead
            async for chunk in it:
                delta = chunk.choices[0].delta.content if chunk.choices else None
                if delta:
                    yield delta
        except (openai.APIError, httpx.HTTPError, asyncio.TimeoutError) as e:
            raise LLMError(f"LLM stream broke: {type(e).__name__}") from e
        finally:
            await stream.close()
            if stats is not None:
                stats["total_ms"] = int((time.perf_counter() - t0) * 1000)

    # ------------------------------------------------------------------ request/response
    async def _complete(self, messages: list[dict], *, json_mode: bool, temperature: float, max_tokens: int) -> str:
        async def attempt(provider, client, model):
            kwargs = self._kwargs(provider, model, messages, json_mode, temperature, max_tokens)
            resp = await asyncio.wait_for(client.chat.completions.create(**kwargs), timeout=self.s.llm_timeout)
            return resp.choices[0].message.content or ""

        return await self._walk(attempt, json_mode=json_mode)

    async def chat_json(self, messages: list[dict], temperature: float = 0.6, max_tokens: int = 700,
                        prose_key: str | None = None) -> dict:
        """prose_key: if the model insists on answering in plain prose, return {prose_key: text}
        instead of failing (for the tutor, a reply without analysis beats no reply)."""
        last: Exception | None = None
        json_mode = True
        raw = ""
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
