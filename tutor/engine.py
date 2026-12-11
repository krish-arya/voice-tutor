"""TutorEngine: runs one learner session. Transport-agnostic: it needs `send(dict)` and `send_bytes(bytes)`.

Streaming turn pipeline (everything overlaps):

    mic frames ──► Deepgram live ──(pause)──► speculative turn: LLM stream ─► FieldStream ─► SegmentPlanner
                                                                                    │
                  learner really done? ──► release: commit learner msg + flush ◄── Speaker (TTS per segment)

* Listening. The browser streams 16 kHz PCM while the learner talks; Deepgram transcribes it live.
* Speculation. When the browser's VAD sees ~200 ms of silence it sends `listen_pause`: we ask Deepgram
  to finalise and immediately start the turn *speculatively* (output held, no state touched). If the
  learner keeps talking (`listen_resume`) it is cancelled; when they're really done (`listen_end`, after
  the full hangover) it is released and its audio, usually already synthesised, plays at once.
* Streaming reply. LLM tokens -> FieldStream (top-level JSON fields as they complete) -> SegmentPlanner
  (spoken segments, in order) -> Speaker (TTS per segment as soon as it exists, audio out in order).

State is only mutated at two commit points, never across an await, so a cancelled turn can't leave
half-written state:
  1. release   -> the learner's message joins the history (speech turns: only once they're done)
  2. LLM done  -> analysis (correction, facts, level, topic) + Riya's message
  * interrupted before 2 -> Riya's message is stored as only what the learner actually heard
  * interrupted after 2  -> her message is truncated to the segments that were heard
"""
import asyncio
import base64
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from .config import Settings, settings as default_settings
from .corrections import CorrectionDecision, SegmentPlanner, should_speak
from .jsonstream import FieldStream
from .llm import LLMClient, LLMError, parse_json_loose
from .proficiency import ProficiencyTracker
from .pronunciation import PronJudge, check_attempt, combine, flag_words, mark_uncertain, standard_ipa
from .prompts import (LEVEL_NAMES, LEVEL_STYLE, OPENING_DIRECTIVE, OPENING_DIRECTIVE_BEGINNER, SYSTEM_PROMPT, TOPICS,
                      context_message, topic_change_directive, topic_keyterms, topic_label, warmup_opening_directive,
                      warmup_section)
from .schema import Correction, TutorTurn, _norm, _s
from .session import HindiUse, MistakeRecord, ReviewItem, SessionState
from .speaker import Speaker
from .stt import NoSpeechError, SpeechToText, STTError
from .stt_live import RATE, LiveSTT, Utterance
from .summary import build_summary
from .tts import Segment, TextToSpeech, speed_for_level, trim_silence, wav_bytes
from .turns import TurnCtx, TurnManager

log = logging.getLogger(__name__)

Send = Callable[[dict], Awaitable[None]]
SendBytes = Callable[[bytes], Awaitable[None]]

# checked in this order: the more specific scenarios first ("a call about my late order" is customer care,
# not the restaurant)
_TOPIC_KEYWORDS = {
    "job_interview": ("interview", "job", "naukri"),
    "doctor": ("doctor", "clinic", "hospital", "medical", "medicine", "sick", "dawai"),
    "customer_care": ("customer care", "customer service", "complaint", "helpline", "call cent", "refund"),
    "bank": ("bank", "atm", "loan", "upi"),
    "office": ("office", "colleague", "manager", "meeting", "workplace", "boss"),
    "travel": ("travel", "trip", "station", "train", "airport", "flight", "direction", "safar"),
    "shopping": ("shop", "store", "buy", "market", "mall", "bargain", "kharid"),
    "restaurant": ("restaurant", "food", "order", "waiter", "khana", "menu"),
    "introduction": ("introduc", "myself", "about me", "parichay"),
    "everyday": ("everyday", "daily", "casual", "general", "chit"),
}

JSON_REMINDER = "Answer with the single JSON object described in the first system message, keys in that order, and nothing else."
MAX_REVIEW = 2
WORD_SPEED = 0.7       # "say it slowly" for the pronunciation spotlight
WARM_EVERY_S = 25      # keep provider connections hot while a session is open
# Said by the browser when Riya's real reply is slow to start, so the learner hears she's listening. Neutral on
# purpose: "Right." sounds like agreeing with a sentence that is about to be corrected; "Hmm." is too short in Aura.
FILLERS = ("Okay.", "Mm-hmm.", "I see.", "Got it.")
FILLER_DELAY_S = 4     # made after the opening greeting, so they don't compete with it for TTS


def match_topic(free_text: str) -> str:
    """Map the LLM's free-text new_topic onto a built-in scenario when it obviously is one."""
    t = free_text.lower()
    for key, words in _TOPIC_KEYWORDS.items():
        if any(w in t for w in words):
            return key
    return free_text.strip()[:60]


def parse_review(items) -> list[ReviewItem]:
    """Sanitise warm-up items coming from the browser (it's user-controlled storage)."""
    out = []
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict):
            continue
        said, corrected = str(it.get("said") or "")[:200].strip(), str(it.get("corrected") or "")[:200].strip()
        if said and corrected and _norm(said) != _norm(corrected):
            out.append(ReviewItem(str(it.get("id") or "")[:40], said, corrected, str(it.get("explanation_hi") or "")[:200]))
        if len(out) >= MAX_REVIEW:
            break
    return out


def looks_fixed(learner_text: str, corrected: str) -> bool:
    """Backup judge when the LLM leaves review_result out: most of the corrected words are there."""
    want = _norm(corrected).split()
    got = set(_norm(learner_text).split())
    return bool(want) and sum(w in got for w in want) / len(want) >= 0.8


@dataclass
class Listen:
    """One learner utterance, from the first audio frame until its turn is released."""
    seq: int | None
    mode: str                     # "turn" | "word"
    word: str | None
    utt: Utterance
    t_end: float | None = None    # estimated end of speech (perf_counter), set on pause/end
    spec: TurnCtx | None = None   # speculative turn running for this utterance
    spec_text: str = ""
    spec_final: bool = False      # spec_text is Deepgram's *final* text (not an interim guess)
    pause_task: asyncio.Task | None = None
    confirm_task: asyncio.Task | None = None


class TutorEngine:
    def __init__(self, send: Send, llm: LLMClient, stt: SpeechToText, tts: TextToSpeech,
                 settings: Settings = default_settings, send_bytes: SendBytes | None = None,
                 judge: PronJudge | None = None):
        self._send = send
        self._send_bytes = send_bytes or (lambda b: asyncio.sleep(0))
        self.llm, self.stt, self.tts, self.s = llm, stt, tts, settings
        self.judge = judge or PronJudge(settings)
        self._ipa: dict[str, asyncio.Task] = {}   # word -> standard IPA lookup (pronunciation judge)
        self.live = LiveSTT(settings, stt, on_update=self._on_stt_update)
        self.turns = TurnManager()
        self.state: SessionState | None = None
        self.listen: Listen | None = None
        self.dropped_events = 0  # stale events suppressed (reported in eval)
        self._side: set[asyncio.Task] = set()  # pronunciation, captions, warm-up: never cancel turns
        self._warm_task: asyncio.Task | None = None
        self._fillers: dict[float, list[dict]] = {}   # voice speed -> filler clips already made

    # ------------------------------------------------------------------ output gate
    async def emit(self, ctx: TurnCtx | None, payload: dict) -> bool:
        """The single gate every turn-scoped event passes through."""
        if ctx is None:
            await self._send(payload)
            return True
        if not self.turns.is_current(ctx.tid):
            self.dropped_events += 1
            log.debug("dropped stale %s from turn %s (current %s)", payload.get("type"), ctx.tid, self.turns.current)
            return False
        payload["turn_id"], payload["client_seq"] = ctx.tid, ctx.client_seq
        if not ctx.live:
            ctx.held.append(payload)
        else:
            await self._send(payload)
        return True

    async def emit_audio(self, ctx: TurnCtx, frame: bytes) -> bool:
        if not self.turns.is_current(ctx.tid):
            self.dropped_events += 1
            return False
        if not ctx.live:
            ctx.held.append(frame)
        else:
            ctx.mark("first_audio")
            await self._send_bytes(frame)
        return True

    async def _release(self, ctx: TurnCtx, words=None) -> None:
        """The learner has really finished: commit their message and let the held output out."""
        if ctx.live or not self.turns.is_current(ctx.tid):
            return
        ctx.mark("released")
        if words is not None:
            ctx.words = words
        if ctx.on_release:
            ctx.on_release(ctx)
        while ctx.held:  # the turn task may append while we flush; drain until empty, then go live
            item = ctx.held.pop(0)
            if not self.turns.is_current(ctx.tid):
                return
            if isinstance(item, bytes):
                ctx.mark("first_audio")
                await self._send_bytes(item)
            else:
                await self._send(item)
        ctx.live = True
        ctx.released.set()

    # ------------------------------------------------------------------ session
    async def start(self, topic: str, level: int | None, client_seq: int | None = None, review=None) -> TurnCtx:
        topic = topic if topic in TOPICS else "everyday"
        self.turns.cancel()
        self.state = SessionState(topic=topic, proficiency=ProficiencyTracker.starting_at(level),
                                  review_queue=parse_review(review))
        self.live.set_keyterms(topic_keyterms(topic))   # before connecting, so the first socket has them
        self.live.connect()  # ~2 s to open from here: do it now, not when the learner first speaks
        if self._warm_task is None:
            self._warm_task = asyncio.create_task(self._keep_warm())
        await self.emit(None, {
            "type": "session_started",
            "session_id": self.state.session_id,
            "topic": topic,
            "topic_label": topic_label(topic),
            "level": self.state.level,
            "level_name": LEVEL_NAMES[self.state.level],
            "level_auto": self.state.proficiency.auto,
            "warmup": len(self.state.review_queue),
            "streaming_stt": self.live.enabled,
        })
        if self.s.fillers:
            self._side_task(self._send_fillers(speed_for_level(self.state.level)))
        if self.state.review_queue:
            directive = warmup_opening_directive(self.state.review_queue[0].said)
        else:
            directive = OPENING_DIRECTIVE_BEGINNER if self.state.level <= 2 else OPENING_DIRECTIVE
        return self.turns.begin(lambda ctx: self._turn(ctx, directive=directive), client_seq=client_seq)

    async def _send_fillers(self, speed: float) -> None:
        """Short "Okay." clips in Riya's voice, for the browser to play while a reply is on its way.
        Only the browser plays them, so they never enter the history and the latency numbers still measure
        the real reply. Clips from a fallback voice (mp3) are skipped: a filler in a different voice is worse
        than none."""
        try:
            items = self._fillers.get(speed)
            if items is None:
                await asyncio.sleep(FILLER_DELAY_S)
                items = []
                for text in FILLERS:
                    with contextlib.suppress(Exception):
                        mime, audio = await self.tts.synthesize(Segment(text, "en", "filler"), speed)
                        if mime == "audio/wav":
                            clip = wav_bytes(trim_silence(audio[44:]))
                            items.append({"text": text, "data": base64.b64encode(clip).decode()})
                if not items:
                    return
                self._fillers[speed] = items
            await self.emit(None, {"type": "fillers", "items": items})
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.info("fillers not sent: %r", e)

    async def _keep_warm(self) -> None:
        while True:
            speed = speed_for_level(self.state.level) if self.state else 1.0
            await asyncio.gather(self.llm.warm(), self.tts.warm(speed), return_exceptions=True)
            await asyncio.sleep(WARM_EVERY_S)

    def _require_session(self) -> SessionState:
        if self.state is None:
            raise RuntimeError("session not started")
        return self.state

    def close(self) -> None:
        self.turns.cancel()
        for t in [*self._side, self._warm_task, *self._ipa.values()]:
            if t:
                t.cancel()
        if self.listen:
            self._drop_listen_tasks(self.listen)
        self._side_task(self.live.close())

    def _side_task(self, coro) -> None:
        t = asyncio.create_task(coro)
        self._side.add(t)
        t.add_done_callback(self._side.discard)

    # ------------------------------------------------------------------ typed / menu input
    def submit_text(self, text: str, client_seq: int | None = None) -> TurnCtx | None:
        self._require_session()
        text = text.strip()[:1000]
        if not text:
            return None
        self._abandon_listen()
        ctx = self.turns.begin(lambda c: self._turn(c), client_seq=client_seq, user_text=text)
        self._commit_user(ctx)  # typed text is final: commit point 1 straight away
        return ctx

    def change_topic(self, topic: str, client_seq: int | None = None) -> TurnCtx:
        st = self._require_session()
        self._abandon_listen()
        self.turns.cancel()
        st.set_topic(topic)
        self.live.set_keyterms(topic_keyterms(st.topic))
        st.add_note(f"[Topic changed by learner to: {topic_label(topic)}]", self.turns.current)
        self._side_task(self._send({"type": "topic_changed", "topic": st.topic, "label": topic_label(st.topic),
                                    "by": "menu", "client_seq": client_seq}))
        return self.turns.begin(lambda ctx: self._turn(ctx, directive=topic_change_directive(topic)), client_seq=client_seq)

    def end(self, client_seq: int | None = None) -> TurnCtx:
        self._require_session()
        self._abandon_listen()
        return self.turns.begin(self._summary_turn, client_seq=client_seq)

    async def interrupt(self, turn_id: int | None, played_segments: int) -> None:
        """Learner started talking (or pressed the mic) while the tutor was busy/speaking."""
        st = self._require_session()
        ctx = self.turns.ctx
        cancelled = self.turns.cancel()
        truncated = False
        if turn_id is not None:
            if ctx is not None and ctx.tid == turn_id and ctx.live and not ctx.assistant_committed:
                # cut off before the reply was complete: remember only what they actually heard
                heard = ctx.spoken[: max(0, played_segments)]
                if heard:
                    st.add_assistant(" ".join(heard), ctx.tid, heard)
                    truncated = st.mark_interrupted(ctx.tid, len(heard))
            else:
                truncated = st.mark_interrupted(turn_id, played_segments)
        log.info("interrupt: turn=%s played=%s cancelled_running=%s truncated=%s", turn_id, played_segments, cancelled, truncated)
        await self.emit(None, {"type": "interrupt_ack", "turn_id": turn_id, "truncated": truncated,
                               "cancelled_processing": cancelled is not None})

    # ------------------------------------------------------------------ streaming speech input
    def listen_start(self, client_seq: int | None, mode: str = "turn", word: str | None = None) -> None:
        self._require_session()
        L = self.listen
        if L and L.mode == "turn" and mode == "turn":
            # they spoke again before the last utterance became a turn (a long pause, or they
            # interrupted Riya's "thinking"): it is all one message, keep building the same utterance
            self._drop_listen_tasks(L)
            L.seq, L.t_end = client_seq, None
            return
        if L:
            self._abandon_listen()
        self.listen = Listen(client_seq, mode, word, self.live.begin())

    async def feed_audio(self, pcm: bytes) -> None:
        if self.listen:
            await self.live.feed(self.listen.utt, pcm)

    async def listen_pause(self, silence_ms: int = 0) -> None:
        """Browser VAD: a short silence. The learner may be done: get the final words and start
        working on the answer now, without showing or saying anything yet."""
        L = self.listen
        if not L or L.mode != "turn":
            return
        L.t_end = time.perf_counter() - max(0, silence_ms) / 1000
        await self.live.flush(L.utt)
        if L.utt.text and not L.utt.interim:
            # Deepgram already finalised every word (its own endpointing): start on that right away.
            # An interim guess is not worth starting on: interims lag ~1 s, so it nearly always misses
            # the last words and the work is thrown away.
            self._speculate(L, L.utt.text, final=False)
        if L.pause_task:
            L.pause_task.cancel()
        L.pause_task = asyncio.create_task(self._after_flush(L))

    async def _after_flush(self, L: Listen) -> None:
        """Deepgram's final words for the pause arrived (~0.4 s): re-speculate if the guess was wrong."""
        try:
            async with asyncio.timeout(1.5):
                while not L.utt.broken and not L.utt.settled:
                    L.utt.flushed.clear()
                    await L.utt.flushed.wait()
        except TimeoutError:
            return
        if self.listen is not L or L.t_end is None or L.utt.broken:
            return
        final = L.utt.text
        if not final:
            return
        if L.utt.tail_dropped:  # Deepgram lost the last word: get it before thinking about the answer
            final = await self.live.repair(L.utt)
            if self.listen is not L or L.t_end is None:
                return
        if L.spec and _norm(final) == _norm(L.spec_text):
            L.spec_final, L.spec_text = True, final
        else:
            self._speculate(L, final, final=True)
        if L.spec:
            L.spec.mark("stt_final")

    def listen_resume(self) -> None:
        """The learner carried on talking: the speculative answer is thrown away, nobody saw it."""
        L = self.listen
        if L:
            self._drop_listen_tasks(L)
            L.t_end = None

    async def listen_end(self, silence_ms: int = 0) -> None:
        L = self.listen
        if not L:
            return
        if L.t_end is None:
            L.t_end = time.perf_counter() - max(0, silence_ms) / 1000
        if L.mode == "word":
            self.listen = None
            self._side_task(self._check_word(L))
            return
        if L.spec and L.spec_final and not L.spec.live:
            # the pause already gave us the final words and nothing was said since: release now
            self.listen = None
            await self._release(L.spec, words=L.utt.rest_text.words if L.utt.rest_text else L.utt.words)
            self._side_task(self._late_words(L))
            return
        if L.confirm_task is None or L.confirm_task.done():
            L.confirm_task = asyncio.create_task(self._confirm(L))

    async def _confirm(self, L: Listen) -> None:
        if not L.spec and L.utt.text and not L.utt.interim:
            self._speculate(L, L.utt.text, final=False)  # LLM starts while Deepgram finalises
        try:
            tr = await self.live.finalize(L.utt)
        except NoSpeechError:
            if self.listen is L:
                self._abandon_listen()
                await self.emit(None, {"type": "no_speech", "client_seq": L.seq,
                                       "message": "I didn't catch that. Please speak a little louder or closer to the mic."})
            return
        except STTError as e:
            if self.listen is L:
                self._abandon_listen()
                await self.emit(None, {"type": "error", "where": "stt", "client_seq": L.seq,
                                       "message": f"{e}. You can also type your answer."})
            return
        if self.listen is not L:
            return  # superseded while we waited
        self.listen = None
        stt_at = time.perf_counter()
        if L.spec and _norm(tr.text) == _norm(L.spec_text) and self.turns.is_current(L.spec.tid):
            L.spec.mark("stt_final", stt_at)
            await self._release(L.spec, words=tr.words)
        else:
            if L.spec:
                log.info("speculation missed: %r -> %r", L.spec_text, tr.text)
            ctx = self._begin_speech_turn(L, tr.text, live=False, words=tr.words)
            ctx.mark("stt_final", stt_at)
            await self._release(ctx, words=tr.words)

    async def _late_words(self, L: Listen) -> None:
        """After an early release, make sure no trailing words were missed (rare: VAD said silence)."""
        with contextlib.suppress(STTError):
            tr = await self.live.finalize(L.utt)
            if _norm(tr.text) != _norm(L.spec_text):
                log.info("late words after release: %r -> %r", L.spec_text, tr.text)

    def _speculate(self, L: Listen, text: str, final: bool) -> None:
        if L.spec and _norm(text) == _norm(L.spec_text) and self.turns.is_current(L.spec.tid):
            L.spec_final = L.spec_final or final
            return
        L.spec_text, L.spec_final = text, final
        L.spec = self._begin_speech_turn(L, text, live=False)
        L.spec.marks["speculative"] = 1

    def _begin_speech_turn(self, L: Listen, text: str, live: bool, words: list | None = None) -> TurnCtx:
        ctx = self.turns.begin(lambda c: self._turn(c), client_seq=L.seq, live=live, t_end=L.t_end,
                               user_text=text, on_release=self._commit_user)
        # the LLM starts right away (speculation), so it needs the word confidences now, not at release.
        # Set before the turn task first runs; mark_uncertain ignores words that don't match the text.
        if words is None:
            words = L.utt.rest_text.words if L.utt.rest_text else L.utt.words
        ctx.words = list(words)
        ctx.mark("turn_start")
        return ctx

    def _for_llm(self, ctx: TurnCtx) -> tuple[str, set[str]]:
        """The learner's words as the LLM sees them: unsure words marked "(?)"; plus those words."""
        return mark_uncertain(ctx.user_text or "", ctx.words, self.s.pron_flag_below)

    def _misheard_only(self, ctx: TurnCtx, corr: Correction) -> bool:
        """The correction only replaces words STT was unsure of ("harian wee heater" -> "waiter"):
        it is fixing the speech recognition, not the learner. The prompt forbids this, but the model
        still does it sometimes, so it is enforced here. A real fix elsewhere in the sentence
        ("I go" -> "I went") keeps the correction."""
        unsure = self._for_llm(ctx)[1]
        orig = {_norm(w) for w in corr.original.split()}
        hit = unsure & orig
        if not hit:
            return False
        fixed = {_norm(w) for w in corr.corrected.split()}
        changed_unsure = any(u not in fixed for u in hit)
        return changed_unsure and (orig - unsure) <= fixed

    def _drop_listen_tasks(self, L: Listen) -> None:
        for t in (L.pause_task, L.confirm_task):
            if t:
                t.cancel()
        L.pause_task = L.confirm_task = None
        if L.spec and not L.spec.live and self.turns.is_current(L.spec.tid):
            self.turns.cancel()
        L.spec, L.spec_text, L.spec_final = None, "", False

    def _abandon_listen(self) -> None:
        if self.listen:
            self._drop_listen_tasks(self.listen)
            self.listen = None

    def _on_stt_update(self, utt: Utterance, final: bool) -> None:
        L = self.listen
        if L and L.utt is utt and L.mode == "turn":
            self._side_task(self._send({"type": "caption", "text": utt.best, "final": final, "client_seq": L.seq}))

    # ------------------------------------------------------------------ pronunciation spotlight
    def say_word(self, word: str) -> None:
        self._ipa_task(word)  # the judge needs it; looked up while Riya says the word
        self._side_task(self._say_word(word))

    def _ipa_task(self, word: str) -> asyncio.Task | None:
        if not self.judge.enabled:
            return None
        key = _norm(word)
        t = self._ipa.get(key)
        if t is None or (t.done() and (t.cancelled() or not t.result())):
            t = self._ipa[key] = asyncio.create_task(standard_ipa(self.llm, word))
        return t

    async def _say_word(self, word: str) -> None:
        ev = {"type": "word_audio", "word": word}
        try:
            mime, audio = await self.tts.synthesize(Segment(f"{word}. {word}.", "en", "word"), WORD_SPEED)
            ev.update(mime=mime, data=base64.b64encode(audio).decode())
        except Exception as e:
            log.warning("word tts failed: %r", e)
            ev["fallback"] = True  # browser reads it with speechSynthesis
        await self.emit(None, ev)

    async def _judge_word(self, word: str, wav: bytes) -> dict | None:
        ipa = ""
        if t := self._ipa_task(word):
            with contextlib.suppress(Exception):
                ipa = await asyncio.wait_for(asyncio.shield(t), 3)
        return await self.judge.judge(word, wav, ipa)

    async def _check_word(self, L: Listen) -> None:
        st = self._require_session()
        ev = {"type": "pron_result", "word": L.word}
        # the audio model listens to the same recording while Deepgram finalises (~2.5 s vs ~0.4 s)
        judging = asyncio.create_task(self._judge_word(L.word, wav_bytes(bytes(L.utt.pcm), RATE))) \
            if self.judge.enabled and L.utt.pcm else None
        try:
            tr = await self.live.finalize(L.utt)
            res = combine(check_attempt(L.word, tr.text, tr.words), await judging if judging else None)
        except NoSpeechError:
            if judging:
                judging.cancel()
            res = {"ok": False, "confidence": None, "heard": "", "message": "I couldn't hear anything. Try again a bit louder."}
        except STTError as e:
            if judging:
                judging.cancel()
            await self.emit(None, {**ev, "error": str(e)})
            return
        fix = next((f"{i['part']}: {i['tip']}" for i in res.get("issues", []) if i.get("tip")), "")
        res.pop("opinions", None)
        st.pron.attempt(_norm(L.word), res["ok"], res.get("score"), fix)
        await self.emit(None, {**ev, **res})

    # ------------------------------------------------------------------ commit point 1
    def _commit_user(self, ctx: TurnCtx) -> None:
        st = self._require_session()
        if ctx.user_committed or not ctx.user_text:
            return
        st.add_user(self._for_llm(ctx)[0], ctx.tid)   # history keeps the "(?)" marks for later turns
        ctx.user_committed = True
        ev = {"type": "transcript", "text": ctx.user_text, "turn_id": ctx.tid, "client_seq": ctx.client_seq}
        if ctx.words:
            flags = flag_words(ctx.words, self.s.pron_flag_below)
            for f in flags:
                st.pron.flag(f["key"], f["confidence"])
            ev.update(words=[w.word for w in ctx.words], flags=flags)
        ctx.held.insert(0, ev)  # goes out first: on release (speech) or when the turn starts (typed)

    # ------------------------------------------------------------------ the turn
    def _messages(self, ctx: TurnCtx, directive: str | None, warmup: ReviewItem | None) -> list[dict]:
        st = self._require_session()
        messages = [{"role": "system", "content": SYSTEM_PROMPT}]   # static: prompt-cache hit
        messages += st.llm_messages(self.s.history_messages)
        if ctx.user_text and not ctx.user_committed:
            messages.append({"role": "user", "content": self._for_llm(ctx)[0]})  # speculative: not in history yet
        extra = context_message(st.topic, st.level, st.facts)
        if warmup:
            nxt = st.review_queue[1].said if len(st.review_queue) > 1 else None
            extra += "\n\n" + warmup_section(warmup.said, warmup.corrected, nxt)
        if directive:
            extra += "\n\n" + directive
        messages.append({"role": "system", "content": f"{extra}\n\n{JSON_REMINDER}"})
        return messages

    def _decide(self, ctx: TurnCtx, warmup: ReviewItem | None, corr: Correction | None, f: dict) -> CorrectionDecision:
        st = self._require_session()
        if corr is None:
            return CorrectionDecision(None, False, "")
        if self._misheard_only(ctx, corr):
            return CorrectionDecision(None, False, "only a misheard word - not the learner's mistake")
        if warmup:
            return CorrectionDecision(corr, False, "warm-up turn - Riya already gave feedback")
        intent = _s(f.get("intent")).lower() or "answer"
        turn = st.learner_turns + (0 if ctx.user_committed else 1)
        speak, why = should_speak(corr, intent, turn, st.last_spoken_correction_turn)
        return CorrectionDecision(corr, speak, why)

    async def _turn(self, ctx: TurnCtx, *, directive: str | None = None) -> None:
        st = self._require_session()
        speaker: Speaker | None = None
        stats: dict = {}
        try:
            if ctx.live and ctx.held:  # typed text: its transcript event
                pending, ctx.held = ctx.held, []
                for ev in pending:
                    await self._send(ev)
            await self.emit(ctx, {"type": "status", "state": "thinking"})
            warmup = st.review_queue[0] if (ctx.user_text and st.review_queue) else None
            messages = self._messages(ctx, directive, warmup)
            planner = SegmentPlanner(lambda corr, f: self._decide(ctx, warmup, corr, f))
            speaker = Speaker(ctx, self.tts, self, speed_for_level(st.level))
            fs = FieldStream()
            preview_sent = False

            def speak(segs: list[Segment]) -> None:
                for seg in segs:
                    ctx.mark("first_segment")
                    speaker.add(seg)

            ctx.mark("llm_start")
            try:
                async for delta in self.llm.stream(messages, stats=stats):
                    ctx.mark("llm_first_token")
                    for kind, key, value in fs.feed(delta):
                        speak(planner.on_event(kind, key, value))
                    if planner.decision and planner.decision.correction and not preview_sent:
                        preview_sent = True  # show the correction card while it is being spoken
                        d = planner.decision
                        await self.emit(ctx, {"type": "correction", "correction": {
                            **d.correction.to_dict(), "spoken": d.spoken, "policy": d.reason, "said": ctx.user_text}})
            except LLMError as e:
                if planner.segments:
                    log.warning("llm stream broke after speech started, keeping what was said: %s", e)
                else:
                    raise
            ctx.mark("llm_done")

            data = self._parse_reply(fs, planner)
            if data is None:  # stream gave nothing usable and nothing was said: one robust retry
                data = await self.llm.chat_json(messages, prose_key="reply")
            if "reply" not in data and planner.segments:
                data["reply"] = " ".join(s.text for s in planner.segments if s.role == "reply") or planner.spoken_text
            reply = TutorTurn.from_dict(data)
            speak(planner.finish(data))
            speaker.close()

            await ctx.released.wait()   # speculative turn: only commit once the learner has really finished
            # ---- commit point 2: analysis + Riya's message (no awaits in between)
            events = self._apply_analysis(ctx, reply, planner)
            segs = speaker.segments
            st.add_assistant(" ".join(s.text for s in segs), ctx.tid, [s.text for s in segs])
            ctx.assistant_committed = True

            for ev in events:
                await self.emit(ctx, ev)
            await speaker.wait()
            ctx.mark("done")
            metrics = {**ctx.marks, "llm_model": stats.get("model"), "llm_first_token_ms": stats.get("first_token_ms"),
                       "llm_total_ms": stats.get("total_ms"), "tts_first_byte_ms": speaker.first_ttfb_ms,
                       "segments": len(segs)}
            st.latencies.append(metrics)
            await self.emit(ctx, {"type": "metrics", **metrics})

        except asyncio.CancelledError:
            log.info("turn %s cancelled (%s)", ctx.tid, "speculative" if not ctx.live else "live")
            if speaker:
                speaker.cancel()
            raise
        except STTError as e:
            await self.emit(ctx, {"type": "error", "where": "stt", "message": f"{e}. You can also type your answer."})
        except (LLMError, ValueError) as e:
            # the learner's message (if any) is already in history, so simply speaking again works
            log.warning("llm failure on turn %s: %r", ctx.tid, e)
            detail = str(e) if isinstance(e, LLMError) else "unexpected reply format"
            await self.emit(ctx, {"type": "error", "where": "llm",
                                  "message": f"Riya couldn't answer just now ({detail}). Please say that again."})
        except Exception:
            log.exception("unexpected failure in turn %s", ctx.tid)
            await self.emit(ctx, {"type": "error", "where": "server", "message": "Something went wrong. Please try again."})
        finally:
            if speaker and not speaker.done:
                speaker.close()  # error path: let the sender finish instead of waiting forever
            if self.turns.is_current(ctx.tid):
                await self.emit(ctx, {"type": "status", "state": "idle"})

    def _parse_reply(self, fs: FieldStream, planner: SegmentPlanner) -> dict | None:
        try:
            return parse_json_loose(fs.text)
        except ValueError:
            pass
        if fs.fields:
            return dict(fs.fields)  # stream cut short but some fields arrived complete
        prose = fs.text.strip()
        if prose and "{" not in prose:
            return {"reply": prose}  # model ignored JSON mode: a reply without analysis beats no reply
        return None

    def _apply_analysis(self, ctx: TurnCtx, r: TutorTurn, planner: SegmentPlanner) -> list[dict]:
        """Update the learner model from one LLM reply. Pure state changes, no IO."""
        st = self._require_session()
        user_text = ctx.user_text
        tutor_ev = {
            "type": "tutor",
            "reply": r.reply,
            "hindi_help": r.hindi_help,
            "say_it_in_english": r.say_it_in_english,
            "intent": r.intent,
            "learner_language": r.learner_language,
            "correction": None,
            "hint": r.hint.to_dict() if r.hint else None,
        }
        extra: list[dict] = []
        warmup = st.review_queue[0] if (user_text and st.review_queue) else None
        if warmup and user_text:
            fixed = r.review_result == "fixed" if r.review_result else looks_fixed(user_text, warmup.corrected)
            st.review_queue.pop(0)
            res = {"id": warmup.id, "said": warmup.said, "corrected": warmup.corrected, "attempt": user_text, "fixed": fixed}
            st.review_results.append(res)
            extra.append({"type": "review_result", **res, "remaining": len(st.review_queue)})
        if user_text:
            if r.intent == "change_topic" and r.new_topic:
                new = match_topic(r.new_topic)
                if new != st.topic:
                    st.set_topic(new)
                    self.live.set_keyterms(topic_keyterms(new))
                    extra.append({"type": "topic_changed", "topic": new, "label": topic_label(new), "by": "voice"})

            if r.say_it_in_english and r.learner_language != "english":
                st.hindi_uses.append(HindiUse(ctx.tid, user_text, r.say_it_in_english))

            d = planner.decision
            if d and d.correction:
                corr, speak, why = d.correction, d.spoken, d.reason
            else:
                corr = r.correction if r.learner_language == "english" or not r.say_it_in_english else None
                if corr and self._misheard_only(ctx, corr):
                    corr = None
                speak, why = False, "noted - arrived after the reply had started"
            if corr:
                st.mistakes.append(MistakeRecord(ctx.tid, user_text, corr, speak))
                if speak:
                    st.last_spoken_correction_turn = st.learner_turns
                # a correction that touches a word STT was unsure of may be fixing a mishearing, not the
                # learner: show it, but keep it out of the mistake bank so it never comes back as a warm-up
                bankable = not (self._for_llm(ctx)[1] & {_norm(w) for w in corr.original.split()})
                tutor_ev["correction"] = {**corr.to_dict(), "spoken": speak, "policy": why, "said": user_text,
                                          "bankable": bankable}

            added = st.merge_facts(r.facts)
            if added:
                extra.append({"type": "facts", "added": added, "all": dict(st.facts)})

            change = st.proficiency.update(st.learner_turns, user_text, r.learner_language, r.level_estimate,
                                           had_major_error=bool(corr and corr.severity == "major"))
            extra.append({"type": "level", "level": st.level, "level_name": LEVEL_NAMES[st.level],
                          "score": round(st.proficiency.score, 2), "estimate": r.level_estimate,
                          "calibrating": st.proficiency.calibrating})
            if change:
                extra.append({"type": "level_changed", "old": change.old, "new": change.new,
                              "old_name": LEVEL_NAMES[change.old], "new_name": LEVEL_NAMES[change.new],
                              "reason": change.reason, "style": LEVEL_STYLE[change.new]})
        return [tutor_ev, *extra]

    async def _summary_turn(self, ctx: TurnCtx) -> None:
        st = self._require_session()
        await self.emit(ctx, {"type": "status", "state": "summarising"})
        try:
            result = await build_summary(st, self.llm)
            await self.emit(ctx, {"type": "summary", "markdown": result["markdown"], "data": result["data"],
                                  "latencies": st.latencies})
        finally:
            if self.turns.is_current(ctx.tid):
                await self.emit(ctx, {"type": "status", "state": "idle"})
