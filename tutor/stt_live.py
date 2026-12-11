"""Live speech-to-text: one Deepgram streaming connection per learner session.

Why streaming: with the old "record, then upload" flow, STT started only after the learner stopped
and took ~1.9 s from India. Streamed, the audio is already at Deepgram while they talk, and a
`Finalize` message returns the final words ~0.4 s after they stop. Interim results also give the
browser live captions.

The connection is opened when the session starts (that takes 1.7-2.9 s from here, so never on the
critical path) and kept open with KeepAlive between utterances. Every utterance keeps a copy of its
audio, so if the socket drops the same audio goes to the REST path instead (Deepgram REST, then
Groq Whisper) and the learner never notices.

Audio format: 16 kHz mono s16le, sent by the browser in 20 ms frames.
"""
import array
import asyncio
import contextlib
import json
import logging
import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urlencode

import websockets

from .config import Settings
from .pronunciation import Word
from .stt import NoSpeechError, SpeechToText, Transcript
from .tts import wav_bytes

log = logging.getLogger(__name__)

DG_LIVE_URL = "wss://api.deepgram.com/v1/listen"
RATE = 16000
BYTES_PER_S = RATE * 2
KEEPALIVE_EVERY_S = 3.0
MAX_UTTERANCE_S = 60
# Streaming nova-3 (language=multi) sometimes drops the last word when it is finalised soon after the
# learner stops ("...the salary was very" for "...very less."), and no later message brings it back.
# The audio still has it, so compare: on a correct transcript the last word ends 0.07-0.24 s *after*
# the voice energy does; on a dropped word the voice runs ~0.3 s past it. Then just the audio after
# the last recognised word is sent again with some silence behind it (~0.3 s round trip), and if that
# brings nothing back, the whole utterance goes to REST (~2 s from India). Normal turns pay nothing.
TAIL_GAP_S = 0.15
TAIL_PAD_S = 0.5


def _join_fragment(utt: "Utterance", i: int, before: str) -> None:
    """The resent tail comes back as its own sentence ("Less."): continue the sentence it belongs to."""
    if i >= len(utt.finals) or before.rstrip()[-1:] in (".", "?", "!"):
        return
    text, words = utt.finals[i]
    if len(text) > 1 and text[0].isupper() and text[1].islower() and not text.startswith("I "):
        text = text[0].lower() + text[1:]
        if words:
            words[0].word = words[0].word[0].lower() + words[0].word[1:]
    utt.finals[i] = (text, words)


def voice_end_s(pcm: bytes | bytearray) -> float:
    """Seconds into `pcm` (16 kHz s16le) where the last clearly voiced 20 ms frame ends."""
    s = array.array("h", bytes(pcm[: len(pcm) // 2 * 2]))
    n = 320
    frames = range(0, len(s) - n + 1, n)
    rms = lambda i: math.sqrt(sum(v * v for v in s[i:i + n]) / n)  # noqa: E731
    sample = sorted(rms(i) for i in frames[::5]) or [0.0]
    thr = max(250.0, sample[len(sample) // 5] * 4)  # well above the room's noise floor
    for i in reversed(frames):
        if rms(i) > thr:
            return (i + n) / RATE
    return 0.0


@dataclass
class Utterance:
    id: int
    pcm: bytearray = field(default_factory=bytearray)   # everything the learner said (for the REST fallback)
    backlog: bytearray = field(default_factory=bytearray)  # audio that arrived while the socket was connecting
    conn: int | None = None        # connection the utterance's audio went to
    start_s: float = 0.0           # stream time (seconds of audio sent on that connection) where it began
    end_s: float = 0.0             # stream time of the last audio sent
    finalize_at: float = -1.0      # stream time covered by the last Finalize we sent
    flushed_until: float = 0.0     # stream time covered by Deepgram's from_finalize answers
    flushed: asyncio.Event = field(default_factory=asyncio.Event)
    fin_sent: int = 0              # Finalize messages sent for this utterance ...
    fin_acked: int = 0             # ... and from_finalize answers received (Deepgram sends exactly one each)
    broken: bool = False           # audio missed the socket: use REST at the end
    finals: list[tuple[str, list[Word]]] = field(default_factory=list)
    interim: str = ""
    language: str | None = None
    last_word_end: float = 0.0     # stream time where the last final word ends
    tail_checked: bool = False     # a dropped tail was already repaired (or given up on) for this utterance
    rest_text: Transcript | None = None   # REST result, when resending the tail didn't bring the word back
    rest_pcm_len: int = 0
    repair_task: asyncio.Task | None = None

    @property
    def tail_dropped(self) -> bool:
        if self.broken or self.tail_checked or not self.finals or self.conn is None:
            return False
        gap = self.start_s + voice_end_s(self.pcm) - self.last_word_end
        return gap > TAIL_GAP_S

    @property
    def settled(self) -> bool:
        """Deepgram has answered every Finalize. Counting answers is the reliable signal: the covered
        stream time in an answer often ends 10-40 ms short of what was sent, so a time check alone
        sometimes waited out the whole timeout (~1.5 s)."""
        return self.fin_acked >= self.fin_sent or self.flushed_until >= self.finalize_at - 0.03

    @property
    def text(self) -> str:
        return " ".join(t for t, _ in self.finals if t).strip()

    @property
    def best(self) -> str:
        """Final words so far plus the latest guess for the rest (for captions and speculation)."""
        return f"{self.text} {self.interim}".strip()

    @property
    def words(self) -> list[Word]:
        return [w for _, ws in self.finals for w in ws]

    @property
    def duration_ms(self) -> int:
        return int(len(self.pcm) / BYTES_PER_S * 1000)


class LiveSTT:
    def __init__(self, settings: Settings, rest: SpeechToText,
                 on_update: Callable[[Utterance, bool], None] | None = None):
        self.s = settings
        self.rest = rest
        self.on_update = on_update   # (utterance, is_final) -> None, for live captions
        self.enabled = bool(settings.deepgram_api_key)
        self._ws = None
        self._conn_id = 0
        self._audio_s = 0.0
        self._last_send = time.monotonic()
        self._connecting: asyncio.Task | None = None
        self._tasks: list[asyncio.Task] = []
        self._utts: list[Utterance] = []
        self._next_id = 0
        self._closed = False
        self.keyterms: list[str] = []        # the scenario's words (prompts.TOPIC_KEYTERMS)
        self._ws_terms: list[str] = []       # keyterms the open socket was opened with
        self._swap_task: asyncio.Task | None = None
        self._last_audio = 0.0               # monotonic time learner audio was last sent

    @property
    def url(self) -> str:
        q = {
            "model": self.s.deepgram_stt_model, "language": self.s.deepgram_stt_language,
            "encoding": "linear16", "sample_rate": RATE, "channels": 1,
            "interim_results": "true", "punctuate": "true", "endpointing": 300,
        }  # no smart_format: it turns spoken prices into "$2.99" (see stt.py)
        return f"{DG_LIVE_URL}?{urlencode({**q, 'keyterm': self.keyterms}, doseq=True)}"

    # ------------------------------------------------------------ connection
    def connect(self) -> None:
        """Start connecting in the background (idempotent)."""
        if self.enabled and not self._closed and self._ws is None and (self._connecting is None or self._connecting.done()):
            self._connecting = asyncio.create_task(self._connect())

    async def _connect(self) -> None:
        for attempt in range(4):
            if self._closed:
                return
            t = time.perf_counter()
            terms = list(self.keyterms)
            try:
                ws = await self._open()
            except Exception as e:
                log.warning("deepgram live connect failed (attempt %d): %r", attempt + 1, e)
                await asyncio.sleep(0.5 * (attempt + 1))
                continue
            self._adopt(ws, terms)
            log.info("deepgram live connected in %d ms", (time.perf_counter() - t) * 1000)
            await self._after_adopt(ws)
            self._maybe_swap()  # the topic changed while we were connecting
            return
        log.error("deepgram live unavailable; utterances will use the REST fallback")

    async def _open(self):
        return await websockets.connect(self.url, additional_headers={"Authorization": f"Token {self.s.deepgram_api_key}"},
                                        open_timeout=10, ping_interval=None, max_size=2**22)

    def _adopt(self, ws, terms: list[str]) -> None:
        """Make `ws` the socket new audio goes to. No awaits: it happens all at once."""
        self._conn_id += 1
        self._ws, self._audio_s, self._last_send = ws, 0.0, time.monotonic()
        self._ws_terms = terms
        cid = self._conn_id
        self._tasks = [asyncio.create_task(self._reader(ws, cid)), asyncio.create_task(self._keepalive(ws, cid))]

    async def _after_adopt(self, ws) -> None:
        await self._prime(ws)
        cur = self._utts[-1] if self._utts else None
        if cur and cur.backlog and not cur.broken:
            await self._send_audio(cur, b"")

    # ------------------------------------------------------------ topic words
    def set_keyterms(self, terms: list[str]) -> None:
        """New scenario words. Keyterms are fixed per Deepgram socket, so an open socket is swapped for
        a new one: the new one opens in the background and takes over at a quiet moment (no utterance
        in flight, normally while Riya speaks), so no learner audio is ever cut off."""
        self.keyterms = list(terms)
        self._maybe_swap()

    def _maybe_swap(self) -> None:
        if (self._ws is not None and self._ws_terms != self.keyterms and not self._closed
                and (self._swap_task is None or self._swap_task.done())):
            self._swap_task = asyncio.create_task(self._swap())

    def _busy(self) -> bool:
        """An utterance is still using the current socket (audio flowing, or a Finalize unanswered)."""
        u = self._utts[-1] if self._utts else None
        return bool(u and u.conn == self._conn_id and not u.broken
                    and (time.monotonic() - self._last_audio < 1.5 or not u.settled))

    async def _swap(self) -> None:
        while self._ws is not None and self._ws_terms != self.keyterms and not self._closed:
            terms = list(self.keyterms)
            try:
                ws = await self._open()
            except Exception as e:
                log.warning("deepgram keyterm swap: connect failed, keeping the old socket: %r", e)
                return
            deadline = time.monotonic() + 30
            while self._busy() and time.monotonic() < deadline and not self._closed:
                await asyncio.sleep(0.2)
            if self._busy() or self._closed or self._ws is None:
                with contextlib.suppress(Exception):
                    await ws.close()
                return   # never found a quiet moment; the next reconnect picks the new words up
            old_ws, old_tasks = self._ws, self._tasks
            self._adopt(ws, terms)   # old reader's _lost() is now a no-op: its cid is stale
            for t in old_tasks:
                t.cancel()
            log.info("deepgram live: new topic words (%d keyterms)", len(terms))
            await self._after_adopt(ws)
            with contextlib.suppress(Exception):
                await old_ws.send(json.dumps({"type": "CloseStream"}))
                await old_ws.close()

    async def _prime(self, ws) -> None:
        """The first Finalize on a fresh stream is slow (measured ~1.0-1.2 s vs ~0.35 s after), so spend
        it on a little silence now instead of on the learner's first answer."""
        with contextlib.suppress(Exception):
            await ws.send(bytes(int(BYTES_PER_S * 0.3)))
            await ws.send(json.dumps({"type": "Finalize"}))
            self._audio_s += 0.3
            self._last_send = time.monotonic()

    def _lost(self, cid: int) -> None:
        if cid != self._conn_id or self._ws is None or self._closed:
            return
        log.warning("deepgram live connection lost")
        self._ws = None
        for u in self._utts:
            if u.conn == cid and not u.flushed.is_set():
                u.broken = True  # its audio may be half-transcribed; the REST fallback has all of it
                u.flushed.set()
        self.connect()

    async def close(self) -> None:
        self._closed = True
        for t in [*self._tasks, self._connecting, self._swap_task]:
            if t:
                t.cancel()
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.send(json.dumps({"type": "CloseStream"}))
                await self._ws.close()
            self._ws = None

    async def _keepalive(self, ws, cid: int) -> None:
        with contextlib.suppress(Exception):
            while cid == self._conn_id:
                await asyncio.sleep(1.0)
                if time.monotonic() - self._last_send >= KEEPALIVE_EVERY_S:
                    await ws.send(json.dumps({"type": "KeepAlive"}))
                    self._last_send = time.monotonic()

    async def _reader(self, ws, cid: int) -> None:
        try:
            async for raw in ws:
                if isinstance(raw, bytes):
                    continue
                msg = json.loads(raw)
                if msg.get("type") == "Results":
                    self._on_result(msg, cid)
        except Exception as e:
            log.info("deepgram live reader ended: %r", e)
        finally:
            self._lost(cid)

    def _on_result(self, msg: dict, cid: int) -> None:
        start = float(msg.get("start") or 0)
        end = start + float(msg.get("duration") or 0)
        utt = next((u for u in reversed(self._utts) if u.conn == cid and u.start_s <= start + 0.05), None)
        if utt is None:
            return
        alt = (msg.get("channel", {}).get("alternatives") or [{}])[0]
        text = (alt.get("transcript") or "").strip()
        final = bool(msg.get("is_final"))
        if final:
            if text:
                words = [Word(w.get("punctuated_word") or w.get("word") or "", float(w.get("confidence") or 0), w.get("language"))
                         for w in alt.get("words") or []]
                utt.finals.append((text, [w for w in words if w.word]))
                utt.last_word_end = max([utt.last_word_end, *(float(w.get("end") or 0) for w in alt.get("words") or [])])
                langs = alt.get("languages") or []
                utt.language = utt.language or (langs[0] if langs else None)
            utt.interim = ""
        else:
            utt.interim = text
        if msg.get("from_finalize"):
            utt.flushed_until = max(utt.flushed_until, end)
            utt.fin_acked += 1
            if utt.settled:
                utt.flushed.set()
        if self.on_update and (text or final):
            self.on_update(utt, final)

    # ------------------------------------------------------------ utterances
    def begin(self) -> Utterance:
        self._next_id += 1
        utt = Utterance(self._next_id)
        self._utts = [*self._utts[-2:], utt]
        self.connect()
        return utt

    async def feed(self, utt: Utterance, pcm: bytes) -> None:
        if len(utt.pcm) >= MAX_UTTERANCE_S * BYTES_PER_S:
            return
        utt.pcm += pcm
        if utt.broken or not self.enabled:
            return
        if self._ws is None:
            if utt.conn is not None:
                utt.broken = True   # the socket it was using went away mid-utterance
            else:
                utt.backlog += pcm  # still connecting: send it as soon as the socket opens
                self.connect()
            return
        await self._send_audio(utt, pcm)

    async def _send_audio(self, utt: Utterance, pcm: bytes) -> None:
        if utt.conn is None:
            utt.conn, utt.start_s = self._conn_id, self._audio_s
        elif utt.conn != self._conn_id:
            utt.broken = True
            return
        data = bytes(utt.backlog) + pcm if utt.backlog else pcm
        utt.backlog.clear()
        if not data:
            return
        try:
            await self._ws.send(data)
        except Exception:
            utt.broken = True
            self._lost(self._conn_id)
            return
        self._audio_s += len(data) / BYTES_PER_S
        utt.end_s = self._audio_s
        self._last_send = self._last_audio = time.monotonic()

    async def flush(self, utt: Utterance) -> bool:
        """Ask Deepgram to finalise everything heard so far (non-blocking). False if nothing to flush."""
        if utt.broken or self._ws is None or utt.conn != self._conn_id or utt.end_s <= max(utt.finalize_at, utt.flushed_until) + 0.01:
            return False
        utt.finalize_at = utt.end_s
        utt.fin_sent += 1
        utt.flushed.clear()
        try:
            await self._ws.send(json.dumps({"type": "Finalize"}))
        except Exception:
            utt.broken = True
            self._lost(self._conn_id)
            return False
        return True

    async def finalize(self, utt: Utterance, timeout: float = 1.5) -> Transcript:
        """Final transcript of the utterance. ~0.4 s after the learner stops on the live path."""
        if utt.duration_ms < 300:
            raise NoSpeechError("recording too short")
        if self.enabled and not utt.broken and utt.conn is not None:
            await self.flush(utt)
            try:
                async with asyncio.timeout(timeout):
                    while not utt.broken and not utt.settled:
                        utt.flushed.clear()
                        await utt.flushed.wait()
            except TimeoutError:
                # no answer to the Finalize: the tail may only be in the interim result, so keep it
                log.warning("deepgram finalize timed out; using %s", "finals + interim" if utt.best else "REST")
                if not utt.best:
                    utt.broken = True
                else:
                    words = [] if utt.interim else utt.words  # per-word scores only cover the finals
                    return Transcript(text=utt.best, language=utt.language, provider="deepgram-live", words=words)
            if not utt.broken:
                if not utt.text:
                    raise NoSpeechError("no speech detected")
                if utt.repair_task or utt.tail_dropped:
                    await self.repair(utt)
                # REST result, unless the learner said more after it was taken (then the live words are newer)
                if utt.rest_text and len(utt.pcm) - utt.rest_pcm_len < BYTES_PER_S:
                    return utt.rest_text
                return Transcript(text=utt.text, language=utt.language, provider="deepgram-live", words=utt.words)
        log.info("utterance %d -> REST STT fallback (%d ms of audio)", utt.id, utt.duration_ms)
        return await self.rest.transcribe(wav_bytes(bytes(utt.pcm), RATE), "audio/wav", utt.duration_ms,
                                            keyterms=self.keyterms)

    async def repair(self, utt: Utterance) -> str:
        """The live transcript lost its last word(s): get them back. Returns the best text. Shared by
        everyone waiting on the same utterance; never raises (worst case: the live words)."""
        if utt.repair_task is None:
            utt.tail_checked = True
            log.info("utterance %d: voice continues after the last word (%r): recovering it", utt.id, utt.text[-40:])
            utt.repair_task = asyncio.create_task(self._repair(utt))
        with contextlib.suppress(Exception):
            await asyncio.shield(utt.repair_task)
        return utt.rest_text.text if utt.rest_text and len(utt.pcm) - utt.rest_pcm_len < BYTES_PER_S else utt.text

    async def _repair(self, utt: Utterance) -> None:
        t0 = time.perf_counter()
        before = utt.text
        n_finals = len(utt.finals)
        if self._ws is not None and utt.conn == self._conn_id and not utt.broken:
            # 1) resend just the tail, with silence behind it, on the live socket: the new final is
            #    appended to the utterance like any other result
            cut = max(0, int((utt.last_word_end + 0.02 - utt.start_s) * BYTES_PER_S)) // 2 * 2
            tail = bytes(utt.pcm[cut:]) + bytes(int(BYTES_PER_S * TAIL_PAD_S))
            await self._send_audio(utt, tail)
            if await self.flush(utt):
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(1.0):
                        while not utt.broken and not utt.settled:
                            utt.flushed.clear()
                            await utt.flushed.wait()
            if len(utt.text.split()) > len(before.split()):
                _join_fragment(utt, n_finals, before)
                log.info("utterance %d tail recovered live in %d ms: %r", utt.id, (time.perf_counter() - t0) * 1000, utt.text[-50:])
                return
        # 2) whole utterance over REST
        n = len(utt.pcm)
        try:
            tr = await self.rest.transcribe(wav_bytes(bytes(utt.pcm), RATE), "audio/wav", utt.duration_ms,
                                            keyterms=self.keyterms)
        except Exception as e:
            log.warning("tail repair over REST failed (%r); keeping the live words", e)
            return
        if len(tr.text.split()) > len(before.split()):  # only when it heard more: REST can be wrong too
            utt.rest_text, utt.rest_pcm_len = tr, n
            log.info("utterance %d tail recovered over REST in %d ms: %r", utt.id, (time.perf_counter() - t0) * 1000, tr.text[-50:])
