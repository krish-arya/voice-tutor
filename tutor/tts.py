"""Text to speech.

edge-tts (free Microsoft neural voices) gives us an Indian-English voice and a Hindi voice
from the same family, so switching between English replies and Hindi explanations does
not sound like two different products. Deepgram Aura can optionally voice the English
segments (lower latency), but it has no Hindi voices, so Hindi always goes through edge.

Replies are split into sentence-sized segments so the first one can start playing while
the rest are still being synthesised.
"""
import asyncio
import logging
import re
import time
from dataclasses import dataclass

import edge_tts
import httpx

from .config import Settings

log = logging.getLogger(__name__)

DEVANAGARI = re.compile(r"[ऀ-ॿ]")
DEEPGRAM_SPEAK_URL = "https://api.deepgram.com/v1/speak"
EDGE_COOLDOWN_S = 60  # after edge fails, send English to deepgram first for a while


class TTSError(Exception):
    pass


@dataclass
class Segment:
    text: str
    lang: str = "en"  # "en" | "hi"

    @property
    def is_hindi(self) -> bool:
        return self.lang == "hi" or bool(DEVANAGARI.search(self.text))


def split_sentences(text: str, min_chars: int = 18) -> list[str]:
    """Split on sentence ends (incl. Hindi danda) and glue very short bits to the next one."""
    parts = [p.strip() for p in re.split(r"(?<=[.!?।])\s+", text.strip()) if p.strip()]
    out: list[str] = []
    buf = ""
    for p in parts:
        buf = f"{buf} {p}".strip()
        if len(buf) >= min_chars:
            out.append(buf)
            buf = ""
    if buf:
        if out:
            out[-1] = f"{out[-1]} {buf}"
        else:
            out.append(buf)
    return out


def rate_for_level(level: int) -> str:
    """Beginners get a slower voice. One of the knobs the adaptive level turns."""
    return {1: "-20%", 2: "-10%"}.get(level, "+0%")


class TextToSpeech:
    def __init__(self, settings: Settings, http: httpx.AsyncClient | None = None):
        self.s = settings
        self._http = http or httpx.AsyncClient(timeout=settings.tts_timeout)
        self._edge_down_until = 0.0

    async def synthesize(self, seg: Segment, rate: str = "+0%") -> bytes:
        """Returns mp3 bytes. Raises TTSError if every option failed.

        English: the configured provider first, then the other one (if Deepgram is configured).
        Hindi: edge only (Aura has no Hindi voice); the browser's own voice is the last resort.
        """
        if not seg.text.strip():
            raise TTSError("empty text")
        chain = [("edge", lambda: self._edge_retrying(seg, rate))]
        if not seg.is_hindi and self.s.deepgram_api_key:
            dg = ("deepgram", lambda: asyncio.wait_for(self._deepgram(seg.text), timeout=self.s.tts_timeout))
            prefer_dg = self.s.tts_english_provider == "deepgram" or time.monotonic() < self._edge_down_until
            chain = [dg, *chain] if prefer_dg else [*chain, dg]

        last: Exception | None = None
        for name, fn in chain:
            try:
                return await fn()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                last = e
                log.warning("%s tts failed: %r", name, e)
                if name == "edge":  # circuit breaker: don't pay edge's retries on every sentence
                    self._edge_down_until = time.monotonic() + EDGE_COOLDOWN_S
        raise TTSError(f"tts failed: {type(last).__name__}") from last

    async def _edge_retrying(self, seg: Segment, rate: str) -> bytes:
        voice = self.s.tts_voice_hi if seg.is_hindi else self.s.tts_voice_en
        last: Exception | None = None
        for attempt in range(3):  # edge's websocket sometimes resets on connect, retrying usually works
            try:
                return await asyncio.wait_for(self._edge(seg.text, voice, rate), timeout=self.s.tts_timeout)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                last = e
                log.warning("edge tts attempt %d failed: %r", attempt + 1, e)
                if attempt < 2:
                    await asyncio.sleep(0.25 * (attempt + 1))
        raise TTSError(f"edge failed: {type(last).__name__}") from last

    async def _edge(self, text: str, voice: str, rate: str) -> bytes:
        buf = bytearray()
        async for chunk in edge_tts.Communicate(text, voice, rate=rate).stream():
            if chunk["type"] == "audio":
                buf.extend(chunk["data"])
        if not buf:
            raise TTSError("edge-tts returned no audio")
        return bytes(buf)

    async def _deepgram(self, text: str) -> bytes:
        r = await self._http.post(
            DEEPGRAM_SPEAK_URL,
            params={"model": self.s.deepgram_tts_model, "encoding": "mp3"},
            headers={"Authorization": f"Token {self.s.deepgram_api_key}"},
            json={"text": text},
        )
        r.raise_for_status()
        return r.content
