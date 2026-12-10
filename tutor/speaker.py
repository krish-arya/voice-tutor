"""Speaks one turn: streaming TTS per segment, delivered strictly in order.

Segments arrive one by one while the LLM is still writing (SegmentPlanner). Each gets a TTS stream
the moment it is known; up to PREFETCH run at once, so sentence 2 is being synthesised while
sentence 1 is playing. Audio chunks are forwarded as they arrive, but a later segment's audio is
held until the earlier one is fully sent, so the learner always hears them in order.

Wire format (binary websocket frame): 8-byte header + payload
    u8 kind (1 = PCM s16le 24 kHz chunk, 2 = whole MP3 segment) | u8 0 | u16 segment seq | u32 turn id
Each segment is announced first with a JSON {"type": "segment", seq, text, lang, role} event and
closed with {"type": "segment_done", seq}. If every TTS provider fails for a segment, the client gets
{"type": "tts_fallback", ...} and reads it with the browser's own speech synthesis.
"""
import asyncio
import logging
import struct
import time
from dataclasses import dataclass, field
from typing import Protocol

from .tts import AudioChunk, Segment, TextToSpeech
from .turns import TurnCtx

log = logging.getLogger(__name__)

FRAME_PCM, FRAME_MP3 = 1, 2
PREFETCH = 2


def audio_frame(kind: int, seq: int, turn_id: int, data: bytes) -> bytes:
    return struct.pack("<BBHI", kind, 0, seq & 0xFFFF, turn_id & 0xFFFFFFFF) + data


class Out(Protocol):
    async def emit(self, ctx: TurnCtx, payload: dict) -> bool: ...
    async def emit_audio(self, ctx: TurnCtx, frame: bytes) -> bool: ...


@dataclass
class _Seg:
    seq: int
    seg: Segment
    q: asyncio.Queue = field(default_factory=asyncio.Queue)
    task: asyncio.Task | None = None
    ttfb_ms: int | None = None
    provider: str | None = None


class Speaker:
    def __init__(self, ctx: TurnCtx, tts: TextToSpeech, out: Out, speed: float = 1.0):
        self.ctx, self.tts, self.out, self.speed = ctx, tts, out, speed
        self._segs: list[_Seg] = []
        self._queue: asyncio.Queue[_Seg | None] = asyncio.Queue()
        self._sem = asyncio.Semaphore(PREFETCH)
        self._sender = asyncio.create_task(self._send_loop())
        self.first_ttfb_ms: int | None = None

    @property
    def segments(self) -> list[Segment]:
        return [s.seg for s in self._segs]

    def add(self, seg: Segment) -> None:
        s = _Seg(len(self._segs), seg)
        s.task = asyncio.create_task(self._synth(s))
        self._segs.append(s)
        self._queue.put_nowait(s)

    def close(self) -> None:
        """No more segments for this turn."""
        self._queue.put_nowait(None)

    async def wait(self) -> None:
        await self._sender

    @property
    def done(self) -> bool:
        return self._sender.done()

    def cancel(self) -> None:
        self._sender.cancel()
        for s in self._segs:
            if s.task:
                s.task.cancel()

    async def _synth(self, s: _Seg) -> None:
        async with self._sem:
            t = time.perf_counter()
            try:
                async for chunk in self.tts.stream(s.seg, self.speed):
                    if s.ttfb_ms is None:
                        s.ttfb_ms, s.provider = int((time.perf_counter() - t) * 1000), chunk.provider
                    s.q.put_nowait(chunk)
                s.q.put_nowait(None)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # every provider failed (or one died mid-sentence)
                log.warning("tts failed for segment %d (%s): %r", s.seq, s.seg.role, e)
                s.q.put_nowait(e)

    async def _send_loop(self) -> None:
        ctx = self.ctx
        while (s := await self._queue.get()) is not None:
            base = {"seq": s.seq, "text": s.seg.text, "lang": "hi" if s.seg.is_hindi else "en", "role": s.seg.role}
            if s.seq == 0:
                await self.out.emit(ctx, {"type": "status", "state": "speaking"})
            await self.out.emit(ctx, {"type": "segment", **base})
            ctx.spoken.append(s.seg.text)
            got_audio = False
            while True:
                item = await s.q.get()
                if item is None:
                    break
                if isinstance(item, Exception):
                    if not got_audio:
                        await self.out.emit(ctx, {"type": "tts_fallback", **base})
                    break
                chunk: AudioChunk = item
                if not got_audio:
                    got_audio = True
                    ctx.mark("audio_ready")
                    if self.first_ttfb_ms is None:
                        self.first_ttfb_ms = s.ttfb_ms
                kind = FRAME_PCM if chunk.fmt == "pcm" else FRAME_MP3
                await self.out.emit_audio(ctx, audio_frame(kind, s.seq, ctx.tid, chunk.data))
            await self.out.emit(ctx, {"type": "segment_done", "seq": s.seq, "provider": s.provider})
