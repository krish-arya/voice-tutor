"""Streaming text to speech.

Audio is streamed: the first bytes of a sentence reach the browser while the rest is still being
synthesised, as raw 16-bit PCM at 24 kHz (no container, so the browser can schedule it straight
into Web Audio with no decoding step).

Providers, measured from India with a warm connection (first audio byte):
  * Deepgram Aura-2     ~0.45-0.75 s over a kept-open websocket (REST: ~1.1 s)  -> English default
                        English only (no Hindi voice, no Indian accent)
  * OpenAI 4o-mini-tts  ~1.0-1.5 s  Hindi + English, accent steerable by prompt  -> Hindi default
  * edge-tts            ~1.6 s, and it drops connections on this network       -> last-resort fallback (mp3)
A provider that fails is skipped for a minute (circuit breaker), and the browser's own speech
synthesis is the final fallback if everything fails.
"""
import asyncio
import io
import logging
import re
import struct
import time
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass

import contextlib
import json
from urllib.parse import urlencode

import edge_tts
import httpx
import websockets
from openai import AsyncOpenAI, DefaultAsyncHttpxClient

from .config import Settings

log = logging.getLogger(__name__)

DEVANAGARI = re.compile(r"[ऀ-ॿ]")
DEEPGRAM_SPEAK_URL = "https://api.deepgram.com/v1/speak"
DEEPGRAM_SPEAK_WS = "wss://api.deepgram.com/v1/speak"
DG_POOL_SIZE = 2   # current sentence + the next one being prefetched
# Deepgram allows 20 Flush messages per connection per 60 s; past that it warns EXCESSIVE_FLUSH and never
# sends Flushed (the sentence would hang until our timeout). One Flush = one sentence, and the pool is
# shared by every learner on this server, so each socket keeps a sliding count and retires itself early.
DG_FLUSH_LIMIT = 18
DG_FLUSH_WINDOW = 61.0
DG_MAX_SOCKETS = 12
PCM_RATE = 24000
COOLDOWN_S = 60
KEEPALIVE = httpx.Limits(max_connections=50, max_keepalive_connections=10, keepalive_expiry=120)

OPENAI_STYLE = {
    "en": "Warm, friendly female English tutor from India. Natural Indian English accent. Clear and relaxed.",
    "hi": "Warm, friendly female tutor from India speaking simple Hindi, with English words said the Indian way. "
          "Clear and relaxed.",
}


class TTSError(Exception):
    pass


@dataclass
class Segment:
    text: str
    lang: str = "en"   # "en" | "hi"
    role: str = "reply"  # reply | hindi_help | say_english | correction | correction_why | word

    @property
    def is_hindi(self) -> bool:
        return self.lang == "hi" or bool(DEVANAGARI.search(self.text))


@dataclass
class AudioChunk:
    fmt: str     # "pcm" (s16le mono 24 kHz) | "mp3" (one whole segment)
    data: bytes
    provider: str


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


def speed_for_level(level: int) -> float:
    """Beginners get a slower voice. One of the knobs the adaptive level turns."""
    return {1: 0.82, 2: 0.9}.get(level, 1.0)


def wav_bytes(pcm: bytes, rate: int = PCM_RATE) -> bytes:
    hdr = b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt " + struct.pack(
        "<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16) + b"data" + struct.pack("<I", len(pcm))
    return hdr + pcm


def trim_silence(pcm: bytes, threshold: int = 600, pad_ms: int = 20, rate: int = PCM_RATE) -> bytes:
    """Cut the quiet before and after a short clip (s16le mono). Aura puts up to ~250 ms of silence
    in front of a one-word sentence, which would make a filler start late."""
    n = len(pcm) // 2
    samples = struct.unpack(f"<{n}h", pcm[: n * 2])
    loud = [i for i, v in enumerate(samples) if abs(v) > threshold]
    if not loud:
        return pcm
    pad = rate * pad_ms // 1000
    start, end = max(0, loud[0] - pad), min(n, loud[-1] + pad)
    return pcm[start * 2 : end * 2]


class _DGSocket:
    def __init__(self, ws, speed: float):
        self.ws, self.speed, self.busy = ws, speed, False
        self.flushes: deque[float] = deque()

    @property
    def open(self) -> bool:
        return self.ws.state.name == "OPEN"

    def can_flush(self) -> bool:
        cutoff = time.monotonic() - DG_FLUSH_WINDOW
        while self.flushes and self.flushes[0] < cutoff:
            self.flushes.popleft()
        return len(self.flushes) < DG_FLUSH_LIMIT

    def usable(self, speed: float) -> bool:
        return self.open and not self.busy and self.speed == speed and self.can_flush()


class DeepgramSpeakPool:
    """Aura over websockets, kept open between sentences.

    Measured: ~0.45-0.75 s to first audio vs ~1.1 s for a REST request on a warm HTTP connection,
    because a REST request is set up and queued per sentence. A socket handles one sentence at a
    time (Speak + Flush -> audio -> Flushed), so the pool holds one per concurrent sentence.
    """

    def __init__(self, settings: Settings):
        self.s = settings
        self._socks: list[_DGSocket] = []
        self._opening = 0

    def _url(self, speed: float) -> str:
        q = {"model": self.s.deepgram_tts_model, "encoding": "linear16", "sample_rate": PCM_RATE}
        if speed != 1.0:
            q["speed"] = speed
        return f"{DEEPGRAM_SPEAK_WS}?{urlencode(q)}"

    async def _open(self, speed: float) -> _DGSocket:
        self._opening += 1
        try:
            ws = await websockets.connect(self._url(speed), open_timeout=8, ping_interval=15, max_size=2**23,
                                          additional_headers={"Authorization": f"Token {self.s.deepgram_api_key}"})
        finally:
            self._opening -= 1
        return _DGSocket(ws, speed)

    async def prewarm(self, speed: float = 1.0) -> None:
        """Make sure DG_POOL_SIZE idle sockets are open (called at startup and every ~25 s)."""
        self._socks = [k for k in self._socks if k.open]
        need = DG_POOL_SIZE - sum(1 for k in self._socks if k.usable(speed)) - self._opening
        for r in await asyncio.gather(*(self._open(speed) for _ in range(max(0, need))), return_exceptions=True):
            if isinstance(r, _DGSocket):
                self._socks.append(r)

    async def _acquire(self, speed: float) -> _DGSocket:
        self._socks = [k for k in self._socks if k.open]
        for k in self._socks:
            if k.usable(speed):
                k.busy = True
                if not self._opening and not any(x.usable(speed) for x in self._socks):
                    asyncio.create_task(self.prewarm(speed))  # keep a spare ready for the next sentence
                return k
        self._trim()
        k = await self._open(speed)   # none free (or all at their flush limit): pay the handshake this once
        k.busy = True
        self._socks.append(k)
        return k

    def _trim(self) -> None:
        """Close idle sockets that are only waiting out their flush window once the pool gets big."""
        idle = [k for k in self._socks if not k.busy and not k.can_flush()]
        while idle and len(self._socks) >= DG_MAX_SOCKETS:
            k = idle.pop(0)
            self._socks.remove(k)
            asyncio.create_task(k.ws.close())

    async def stream(self, text: str, speed: float) -> AsyncIterator[bytes]:
        k = await self._acquire(speed)
        clean = False
        try:
            # The trailing space matters: Aura holds back a text's final sentence (~560 ms to first audio)
            # but streams it right away when whitespace follows (~310 ms). Measured, same audio either way.
            await k.ws.send(json.dumps({"type": "Speak", "text": text.rstrip() + " "}))
            k.flushes.append(time.monotonic())
            await k.ws.send(json.dumps({"type": "Flush"}))
            while True:
                msg = await k.ws.recv()
                if isinstance(msg, bytes):
                    yield msg
                    continue
                data = json.loads(msg)
                kind = data.get("type")
                if kind == "Flushed":
                    clean = True
                    return
                if kind == "Error" or (kind == "Warning" and data.get("warn_code") == "EXCESSIVE_FLUSH"):
                    if kind == "Warning":  # no Flushed will come: retire this socket for its window
                        k.flushes.extend([time.monotonic()] * DG_FLUSH_LIMIT)
                    raise TTSError(f"deepgram ws: {msg[:200]}")
        finally:
            if clean:
                k.busy = False
            else:  # interrupted mid-sentence (or failed): clear the rest in the background, then reuse
                asyncio.create_task(self._reset(k))

    async def _reset(self, k: _DGSocket) -> None:
        try:
            async with asyncio.timeout(3):
                await k.ws.send(json.dumps({"type": "Clear"}))
                while True:
                    msg = await k.ws.recv()
                    if isinstance(msg, str) and json.loads(msg).get("type") in ("Cleared", "Flushed"):
                        break
            k.busy = False
        except Exception:
            with contextlib.suppress(Exception):
                await k.ws.close()
            if k in self._socks:
                self._socks.remove(k)

    async def close(self) -> None:
        for k in self._socks:
            with contextlib.suppress(Exception):
                await k.ws.close()
        self._socks = []


class TextToSpeech:
    def __init__(self, settings: Settings, http: httpx.AsyncClient | None = None):
        self.s = settings
        self._http = http or httpx.AsyncClient(timeout=httpx.Timeout(settings.tts_timeout, connect=6), limits=KEEPALIVE)
        self._openai = (
            AsyncOpenAI(api_key=settings.openai_api_key, max_retries=0, timeout=settings.tts_timeout,
                        http_client=DefaultAsyncHttpxClient(limits=KEEPALIVE))
            if settings.openai_api_key else None
        )
        self._down_until: dict[str, float] = {}
        self._dg_ws = DeepgramSpeakPool(settings) if settings.deepgram_api_key else None

    # ---------------------------------------------------------------- public
    def providers(self, seg: Segment) -> list[str]:
        have = {"edge": True, "deepgram": bool(self.s.deepgram_api_key), "openai": self._openai is not None}
        if seg.is_hindi:
            order = [self.s.tts_hindi_provider, "openai", "edge"]   # aura has no Hindi voice
        else:
            order = [self.s.tts_english_provider, "deepgram", "openai", "edge"]
        order = [p for p in dict.fromkeys(order) if have.get(p) and not (seg.is_hindi and p == "deepgram")]
        now = time.monotonic()
        return [p for p in order if self._down_until.get(p, 0) <= now] + [p for p in order if self._down_until.get(p, 0) > now]

    async def stream(self, seg: Segment, speed: float = 1.0) -> AsyncIterator[AudioChunk]:
        """Yields audio as it arrives. Falls back to the next provider only before the first byte
        (after that the learner is already hearing this voice). Raises TTSError if nothing worked."""
        if not seg.text.strip():
            raise TTSError("empty text")
        last: Exception | None = None
        for name in self.providers(seg):
            gen = self._provider(name, seg, speed)
            try:
                async with asyncio.timeout(self.s.tts_timeout):
                    first = await anext(gen)
            except asyncio.CancelledError:
                await gen.aclose()
                raise
            except Exception as e:  # StopAsyncIteration, timeouts, http errors
                await gen.aclose()
                last = e
                log.warning("%s tts failed before first byte: %r", name, e)
                self._down_until[name] = time.monotonic() + COOLDOWN_S
                continue
            self._down_until.pop(name, None)
            yield first
            try:
                while True:
                    try:
                        async with asyncio.timeout(self.s.tts_timeout):
                            chunk = await anext(gen)
                    except StopAsyncIteration:
                        return
                    yield chunk
            except asyncio.CancelledError:
                raise
            except Exception as e:  # stalled mid-sentence: keep what was heard, report the rest
                raise TTSError(f"{name} stopped mid-sentence: {type(e).__name__}") from e
            finally:
                await gen.aclose()
        raise TTSError(f"tts failed: {type(last).__name__ if last else 'no provider'}")

    async def synthesize(self, seg: Segment, speed: float = 1.0) -> tuple[str, bytes]:
        """Whole segment at once -> (mime, bytes). Used for the 'hear it slowly' word audio."""
        pcm = bytearray()
        async for c in self.stream(seg, speed):
            if c.fmt == "mp3":
                return "audio/mpeg", c.data
            pcm += c.data
        return "audio/wav", wav_bytes(bytes(pcm))

    async def warm(self, speed: float = 1.0) -> None:
        """Open (or keep open) the TLS connections, so the first sentence doesn't pay a handshake
        (~0.5-1 s from India). Cheap metadata calls, no audio is generated. Aura's speed is fixed per
        socket, so warm the speed the learner will actually hear."""
        jobs = []
        if self._dg_ws is not None:
            jobs.append(self._dg_ws.prewarm(speed))
        if self.s.deepgram_api_key:
            jobs.append(self._http.get("https://api.deepgram.com/v1/models",
                                       headers={"Authorization": f"Token {self.s.deepgram_api_key}"}))
        if self._openai is not None:
            jobs.append(self._openai.models.retrieve(self.s.openai_tts_model))
        for r in await asyncio.gather(*jobs, return_exceptions=True):
            if isinstance(r, Exception):
                log.info("tts warm-up failed: %r", r)

    # ---------------------------------------------------------------- providers
    async def _provider(self, name: str, seg: Segment, speed: float) -> AsyncIterator[AudioChunk]:
        if name == "deepgram":
            src = self._deepgram(seg.text, speed)
        elif name == "openai":
            src = self._openai_tts(seg, speed)
        else:
            async for c in self._edge(seg, speed):
                yield c
            return
        carry = b""  # keep chunks sample-aligned: the network splits bytes anywhere
        async with contextlib.aclosing(src) as g:
            async for raw in g:
                data = carry + raw
                cut = len(data) - (len(data) % 2)
                carry = data[cut:]
                if cut:
                    yield AudioChunk("pcm", data[:cut], name)

    async def _deepgram(self, text: str, speed: float) -> AsyncIterator[bytes]:
        if self._dg_ws is not None:
            sent = False
            try:
                async with contextlib.aclosing(self._dg_ws.stream(text, speed)) as g:
                    async for chunk in g:
                        sent = True
                        yield chunk
                return
            except (TTSError, OSError, websockets.WebSocketException) as e:
                if sent:
                    raise
                log.info("deepgram ws tts unavailable (%r), using REST", e)
        params = {"model": self.s.deepgram_tts_model, "encoding": "linear16", "sample_rate": PCM_RATE, "container": "none"}
        if speed != 1.0:
            params["speed"] = speed
        async with self._http.stream("POST", DEEPGRAM_SPEAK_URL, params=params, json={"text": text},
                                     headers={"Authorization": f"Token {self.s.deepgram_api_key}"}) as r:
            if r.status_code >= 400:
                raise TTSError(f"deepgram {r.status_code}: {(await r.aread())[:200]!r}")
            async for chunk in r.aiter_bytes():
                yield chunk

    async def _openai_tts(self, seg: Segment, speed: float) -> AsyncIterator[bytes]:
        style = OPENAI_STYLE["hi" if seg.is_hindi else "en"]
        if speed < 1.0:
            style += " Speak slowly, for a beginner."
        async with self._openai.audio.speech.with_streaming_response.create(
            model=self.s.openai_tts_model, voice=self.s.openai_tts_voice, input=seg.text,
            response_format="pcm", instructions=style,
        ) as r:
            async for chunk in r.iter_bytes():
                yield chunk

    async def _edge(self, seg: Segment, speed: float) -> AsyncIterator[AudioChunk]:
        voice = self.s.tts_voice_hi if seg.is_hindi else self.s.tts_voice_en
        rate = f"{round((speed - 1) * 100):+d}%"
        buf = io.BytesIO()
        async for chunk in edge_tts.Communicate(seg.text, voice, rate=rate).stream():
            if chunk["type"] == "audio":
                buf.write(chunk["data"])
        if not buf.tell():
            raise TTSError("edge-tts returned no audio")
        yield AudioChunk("mp3", buf.getvalue(), "edge")
