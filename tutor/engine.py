"""TutorEngine: runs one learner session. Transport-agnostic: it only needs an async `send(dict)`.

Turn pipeline:   audio -> STT -> [commit user msg] -> LLM -> [commit analysis + tutor msg] -> TTS segments

State is only mutated at the two commit points, and never across an `await`, so a turn that gets
cancelled midway can never leave half-written state. What each cancellation point means:
  * cancelled during STT  -> nothing committed (the learner is re-speaking anyway)
  * cancelled during LLM  -> learner message stays in history unanswered; the next LLM call sees
                             both messages and is told to answer the latest one
  * interrupted during TTS -> tutor message is truncated to the segments the learner actually heard
"""
import asyncio
import base64
import logging
import re
import time
from collections.abc import Awaitable, Callable

from .config import Settings, settings as default_settings
from .corrections import build_segments, should_speak
from .llm import LLMClient, LLMError
from .proficiency import ProficiencyTracker
from .pronunciation import check_attempt, flag_words
from .prompts import (LEVEL_NAMES, LEVEL_STYLE, OPENING_DIRECTIVE, OPENING_DIRECTIVE_BEGINNER, TOPICS,
                      build_system_prompt, topic_change_directive, topic_label, warmup_opening_directive,
                      warmup_section)
from .schema import TutorTurn, _norm
from .session import HindiUse, MistakeRecord, ReviewItem, SessionState
from .stt import NoSpeechError, SpeechToText, STTError
from .summary import build_summary
from .tts import Segment, TextToSpeech, TTSError, rate_for_level
from .turns import TurnManager

log = logging.getLogger(__name__)

Send = Callable[[dict], Awaitable[None]]

_TOPIC_KEYWORDS = {
    "job_interview": ("interview", "job", "naukri"),
    "restaurant": ("restaurant", "food", "order", "waiter", "khana", "menu"),
    "introduction": ("introduc", "myself", "about me", "parichay"),
    "everyday": ("everyday", "daily", "casual", "general", "chit"),
}


def match_topic(free_text: str) -> str:
    """Map the LLM's free-text new_topic onto a built-in scenario when it obviously is one."""
    t = free_text.lower()
    for key, words in _TOPIC_KEYWORDS.items():
        if any(w in t for w in words):
            return key
    return free_text.strip()[:60]


JSON_REMINDER = "Answer with the single JSON object described in the first system message, and nothing else."
MAX_REVIEW = 2
WORD_RATE = "-35%"  # "say it slowly" for the pronunciation spotlight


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


class TutorEngine:
    def __init__(self, send: Send, llm: LLMClient, stt: SpeechToText, tts: TextToSpeech,
                 settings: Settings = default_settings):
        self._send = send
        self.llm, self.stt, self.tts, self.s = llm, stt, tts, settings
        self.turns = TurnManager()
        self.state: SessionState | None = None
        self.dropped_events = 0  # stale events suppressed (reported in eval)
        # client's own counter for each submission, echoed back so the browser can also
        # discard anything that belongs to an utterance it has since replaced/interrupted
        self._client_seq: dict[int, int | None] = {}
        self._side: set[asyncio.Task] = set()  # pronunciation requests: run beside turns, never cancel them

    def _begin(self, client_seq: int | None, run: Callable[[int], Awaitable[None]]) -> int:
        def runner(tid: int):
            self._client_seq[tid] = client_seq
            for old in [k for k in self._client_seq if k < tid - 20]:
                del self._client_seq[old]
            return run(tid)

        return self.turns.begin(runner)

    # ------------------------------------------------------------------ io
    async def emit(self, turn_id: int | None, payload: dict) -> bool:
        """The single gate every turn-scoped event passes through."""
        if turn_id is not None:
            if not self.turns.is_current(turn_id):
                self.dropped_events += 1
                log.info("dropped stale %s from turn %s (current %s)", payload.get("type"), turn_id, self.turns.current)
                return False
            payload["turn_id"] = turn_id
            payload["client_seq"] = self._client_seq.get(turn_id)
        await self._send(payload)
        return True

    # ------------------------------------------------------- client commands
    async def start(self, topic: str, level: int | None, client_seq: int | None = None, review=None) -> int:
        topic = topic if topic in TOPICS else "everyday"
        self.turns.cancel()
        self.state = SessionState(topic=topic, proficiency=ProficiencyTracker.starting_at(level),
                                  review_queue=parse_review(review))
        await self.emit(None, {
            "type": "session_started",
            "session_id": self.state.session_id,
            "topic": topic,
            "topic_label": topic_label(topic),
            "level": self.state.level,
            "level_name": LEVEL_NAMES[self.state.level],
            "warmup": len(self.state.review_queue),
        })
        if self.state.review_queue:
            directive = warmup_opening_directive(self.state.review_queue[0].said)
        else:
            directive = OPENING_DIRECTIVE_BEGINNER if self.state.level <= 2 else OPENING_DIRECTIVE
        return self._begin(client_seq, lambda tid: self._turn(tid, directive=directive))

    def submit_audio(self, audio: bytes, mime: str | None, duration_ms: int | None, client_seq: int | None = None) -> int:
        self._require_session()
        return self._begin(client_seq, lambda tid: self._turn(tid, audio=audio, mime=mime, duration_ms=duration_ms))

    def submit_text(self, text: str, client_seq: int | None = None) -> int:
        self._require_session()
        return self._begin(client_seq, lambda tid: self._turn(tid, text=text))

    def change_topic(self, topic: str, client_seq: int | None = None) -> int:
        st = self._require_session()
        self.turns.cancel()
        st.set_topic(topic)
        st.add_note(f"[Topic changed by learner to: {topic_label(topic)}]", self.turns.current)
        return self._begin(client_seq, lambda tid: self._turn(tid, directive=topic_change_directive(topic)))

    async def interrupt(self, turn_id: int | None, played_segments: int) -> None:
        """Learner started talking (or pressed the mic) while the tutor was busy/speaking."""
        st = self._require_session()
        cancelled = self.turns.cancel()
        truncated = st.mark_interrupted(turn_id, played_segments) if turn_id is not None else False
        log.info("interrupt: turn=%s played=%s cancelled_running=%s truncated=%s", turn_id, played_segments, cancelled, truncated)
        await self.emit(None, {"type": "interrupt_ack", "turn_id": turn_id, "truncated": truncated,
                               "cancelled_processing": cancelled is not None})

    def end(self, client_seq: int | None = None) -> int:
        self._require_session()
        return self._begin(client_seq, self._summary_turn)

    # ------------------------------------------------- pronunciation spotlight
    def say_word(self, word: str) -> None:
        self._side_task(self._say_word(word))

    def check_word(self, word: str, audio: bytes, mime: str | None, duration_ms: int | None) -> None:
        self._require_session()
        self._side_task(self._check_word(word, audio, mime, duration_ms))

    def _side_task(self, coro) -> None:
        t = asyncio.create_task(coro)
        self._side.add(t)
        t.add_done_callback(self._side.discard)

    def close(self) -> None:
        self.turns.cancel()
        for t in list(self._side):
            t.cancel()

    async def _say_word(self, word: str) -> None:
        ev = {"type": "word_audio", "word": word}
        try:
            audio = await self.tts.synthesize(Segment(f"{word}. {word}.", "en"), WORD_RATE)
            ev.update(mime="audio/mpeg", data=base64.b64encode(audio).decode())
        except TTSError as e:
            log.warning("word tts failed: %s", e)
            ev["fallback"] = True  # browser reads it with speechSynthesis
        await self.emit(None, ev)

    async def _check_word(self, word: str, audio: bytes, mime: str | None, duration_ms: int | None) -> None:
        st = self._require_session()
        ev = {"type": "pron_result", "word": word}
        try:
            tr = await self.stt.transcribe(audio, mime, duration_ms)
            res = check_attempt(word, tr.text, tr.words)
        except NoSpeechError:
            res = {"ok": False, "confidence": None, "heard": "", "message": "I couldn't hear anything. Try again a bit louder."}
        except STTError as e:
            await self.emit(None, {**ev, "error": str(e)})
            return
        st.pron.attempt(_norm(word), res["ok"])
        await self.emit(None, {**ev, **res})

    def _require_session(self) -> SessionState:
        if self.state is None:
            raise RuntimeError("session not started")
        return self.state

    # ------------------------------------------------------------- the turn
    async def _turn(self, tid: int, *, audio: bytes | None = None, mime: str | None = None,
                    duration_ms: int | None = None, text: str | None = None, directive: str | None = None) -> None:
        st = self._require_session()
        t0 = time.perf_counter()
        metrics: dict = {"turn_id": tid}
        try:
            user_text = None
            if audio is not None:
                await self.emit(tid, {"type": "status", "state": "transcribing"})
                try:
                    tr = await self.stt.transcribe(audio, mime, duration_ms)
                except NoSpeechError:
                    await self.emit(tid, {"type": "no_speech",
                                          "message": "I didn't catch that. Please speak a little louder or closer to the mic."})
                    return
                metrics.update(stt_ms=_ms(t0), stt_provider=tr.provider)
                user_text = tr.text
                flags = flag_words(tr.words, self.s.pron_flag_below)
                for f in flags:
                    st.pron.flag(f["key"], f["confidence"])
            elif text is not None:
                user_text = text.strip()[:1000]
                if not user_text:
                    return

            # commit point 1: the learner said this, whatever happens next
            if user_text:
                st.add_user(user_text, tid)
                ev = {"type": "transcript", "text": user_text}
                if audio is not None and tr.words:
                    ev.update(words=[w.word for w in tr.words], flags=flags)
                await self.emit(tid, ev)

            await self.emit(tid, {"type": "status", "state": "thinking"})
            system = build_system_prompt(st.topic, st.level, st.facts)
            warmup = st.review_queue[0] if (user_text and st.review_queue) else None
            if warmup:
                nxt = st.review_queue[1].said if len(st.review_queue) > 1 else None
                system += warmup_section(warmup.said, warmup.corrected, nxt)
            messages = [{"role": "system", "content": system}]
            messages += st.llm_messages(self.s.history_messages)
            if directive:
                messages.append({"role": "system", "content": directive})
            messages.append({"role": "system", "content": JSON_REMINDER})
            t_llm = time.perf_counter()
            reply = TutorTurn.from_dict(await self.llm.chat_json(messages, prose_key="reply", live=True))
            metrics["llm_ms"] = _ms(t_llm)

            # commit point 2: analysis + tutor message (no awaits in between)
            events = self._apply_analysis(tid, user_text, reply, warmup)
            speak_corr = events[0]["correction"]["spoken"] if events and events[0].get("correction") else False
            segments = build_segments(reply, speak_corr)
            st.add_assistant(" ".join(s.text for s in segments), tid, [s.text for s in segments])

            for ev in events:
                await self.emit(tid, ev)
            await self._speak(tid, segments, metrics, t0)
            metrics["total_ms"] = _ms(t0)
            st.latencies.append(metrics)
            await self.emit(tid, {"type": "metrics", **metrics})

        except asyncio.CancelledError:
            log.info("turn %s cancelled after %sms", tid, _ms(t0))
            raise
        except STTError as e:
            await self.emit(tid, {"type": "error", "where": "stt", "message": f"{e}. You can also type your answer."})
        except (LLMError, ValueError) as e:
            # the learner's message (if any) is already in history, so simply speaking again works
            log.warning("llm failure on turn %s: %r", tid, e)
            detail = str(e) if isinstance(e, LLMError) else "unexpected reply format"
            await self.emit(tid, {"type": "error", "where": "llm",
                                  "message": f"Asha couldn't answer just now ({detail}). Please say that again."})
        except TimeoutError:
            await self.emit(tid, {"type": "error", "where": "timeout", "message": "That took too long. Please try again."})
        except Exception:
            log.exception("unexpected failure in turn %s", tid)
            await self.emit(tid, {"type": "error", "where": "server", "message": "Something went wrong. Please try again."})
        finally:
            if self.turns.is_current(tid):
                await self.emit(tid, {"type": "status", "state": "idle"})

    def _apply_analysis(self, tid: int, user_text: str | None, r: TutorTurn,
                        warmup: ReviewItem | None = None) -> list[dict]:
        """Update the learner model from one LLM reply. Pure state changes, no IO."""
        st = self._require_session()
        tutor_ev = {
            "type": "tutor",
            "reply": r.reply,
            "hindi_help": r.hindi_help,
            "say_it_in_english": r.say_it_in_english,
            "intent": r.intent,
            "learner_language": r.learner_language,
            "correction": None,
        }
        extra: list[dict] = []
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
                    extra.append({"type": "topic_changed", "topic": new, "label": topic_label(new), "by": "voice"})

            if r.say_it_in_english and r.learner_language != "english":
                st.hindi_uses.append(HindiUse(tid, user_text, r.say_it_in_english))

            corr = r.correction if r.learner_language == "english" or not r.say_it_in_english else None
            speak, why = should_speak(corr, r.intent, st.learner_turns, st.last_spoken_correction_turn)
            if warmup and corr:
                speak, why = False, "warm-up turn - Asha already gave feedback"
            if corr:
                st.mistakes.append(MistakeRecord(tid, user_text, corr, speak))
                if speak:
                    st.last_spoken_correction_turn = st.learner_turns
                tutor_ev["correction"] = {**corr.to_dict(), "spoken": speak, "policy": why, "said": user_text}

            added = st.merge_facts(r.facts)
            if added:
                extra.append({"type": "facts", "added": added, "all": dict(st.facts)})

            change = st.proficiency.update(st.learner_turns, user_text, r.learner_language, r.level_estimate,
                                           had_major_error=bool(corr and corr.severity == "major"))
            extra.append({"type": "level", "level": st.level, "level_name": LEVEL_NAMES[st.level],
                          "score": round(st.proficiency.score, 2), "estimate": r.level_estimate})
            if change:
                extra.append({"type": "level_changed", "old": change.old, "new": change.new,
                              "old_name": LEVEL_NAMES[change.old], "new_name": LEVEL_NAMES[change.new],
                              "reason": change.reason, "style": LEVEL_STYLE[change.new]})
        return [tutor_ev, *extra]

    async def _speak(self, tid: int, segments: list[Segment], metrics: dict, t0: float) -> None:
        """Synthesise all segments concurrently but deliver them strictly in order, so the first
        sentence starts playing while later ones are still being generated."""
        assert self.state is not None
        rate = rate_for_level(self.state.level)
        sem = asyncio.Semaphore(3)

        async def synth(seg: Segment) -> bytes:
            async with sem:
                return await self.tts.synthesize(seg, rate)

        tasks = [asyncio.create_task(synth(s)) for s in segments]
        try:
            await self.emit(tid, {"type": "status", "state": "speaking"})
            for i, (seg, task) in enumerate(zip(segments, tasks)):
                base = {"seq": i, "total": len(segments), "text": seg.text, "lang": "hi" if seg.is_hindi else "en"}
                try:
                    audio = await task
                except TTSError as e:
                    log.warning("tts failed for segment %d: %s", i, e)
                    # client will read it with the browser's own speech synthesis
                    await self.emit(tid, {"type": "tts_fallback", **base})
                    continue
                if "first_audio_ms" not in metrics:
                    metrics["first_audio_ms"] = _ms(t0)
                await self.emit(tid, {"type": "audio", **base, "mime": "audio/mpeg",
                                      "data": base64.b64encode(audio).decode()})
        finally:
            for t in tasks:
                t.cancel()  # interrupted: don't keep synthesising audio nobody will hear

    async def _summary_turn(self, tid: int) -> None:
        st = self._require_session()
        await self.emit(tid, {"type": "status", "state": "summarising"})
        try:
            result = await build_summary(st, self.llm)
            await self.emit(tid, {"type": "summary", "markdown": result["markdown"], "data": result["data"],
                                  "latencies": st.latencies})
        finally:
            if self.turns.is_current(tid):
                await self.emit(tid, {"type": "status", "state": "idle"})


def _ms(since: float) -> int:
    return int((time.perf_counter() - since) * 1000)
