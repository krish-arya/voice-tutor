"""Thin async LLM wrapper (OpenAI-compatible API, Groq by default).

Groq + Llama 3.3 70B: free tier, ~300-800ms for our short JSON replies, good Hindi/Hinglish
understanding. Anything OpenAI-compatible can be swapped in via LLM_BASE_URL/LLM_MODEL.
"""
import asyncio
import json
import logging
import re

import openai
from openai import AsyncOpenAI

from .config import Settings

log = logging.getLogger(__name__)

# errors worth one retry; auth / bad request are not
_RETRYABLE = (
    asyncio.TimeoutError,
    openai.APITimeoutError,
    openai.APIConnectionError,
    openai.RateLimitError,
    openai.InternalServerError,
)


class LLMError(Exception):
    pass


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
        kwargs = dict(model=self.s.llm_model, messages=messages, temperature=temperature, max_tokens=max_tokens)
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}

        last: Exception | None = None
        for attempt in range(2):
            try:
                resp = await asyncio.wait_for(self._client.chat.completions.create(**kwargs), timeout=self.s.llm_timeout)
                return resp.choices[0].message.content or ""
            except asyncio.CancelledError:
                raise
            except _RETRYABLE as e:
                last = e
                log.warning("llm attempt %d failed: %r", attempt + 1, e)
                await asyncio.sleep(0.4 * (attempt + 1))
            except openai.APIStatusError as e:
                raise LLMError(f"LLM request rejected ({e.status_code})") from e
        raise LLMError(f"LLM unavailable: {type(last).__name__}")

    async def chat_json(self, messages: list[dict], temperature: float = 0.6, max_tokens: int = 700) -> dict:
        last: Exception | None = None
        for _ in range(2):  # one retry if the model returns broken JSON
            raw = await self._complete(messages, json_mode=True, temperature=temperature, max_tokens=max_tokens)
            try:
                return parse_json_loose(raw)
            except json.JSONDecodeError as e:
                last = e
                log.warning("llm returned invalid json: %.200s", raw)
        raise LLMError(f"LLM returned invalid JSON: {last}")

    async def chat_text(self, messages: list[dict], temperature: float = 0.5, max_tokens: int = 900) -> str:
        return (await self._complete(messages, json_mode=False, temperature=temperature, max_tokens=max_tokens)).strip()
