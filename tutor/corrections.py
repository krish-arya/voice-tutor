"""Decides which corrections are *spoken*, and turns the LLM's reply into spoken segments.

Every correction the LLM finds is logged (for the on-screen card and the end-of-session summary),
but only some interrupt the conversation by being spoken. Talking over every small slip is the
fastest way to make a learner stop talking.

Spoken order:  Hindi help (if stuck) -> English version of their Hindi | the correction -> reply.
The LLM writes its JSON keys in that same order, so SegmentPlanner can hand each part to TTS the
moment it is complete, while the rest of the reply is still being generated.
"""
import json
import re
from collections.abc import Callable
from dataclasses import dataclass

from .schema import Correction, TutorTurn, _s
from .tts import Segment, split_sentences

QUIET_INTENTS = {"confused", "change_topic", "question", "end"}

# a sentence end inside streaming text: punctuation (incl. Hindi danda) followed by whitespace
_SENT_END = re.compile(r"[.!?।](?=\s)")
MIN_SEGMENT_CHARS = 14  # glue "Great!" to the next sentence instead of speaking it alone...
FIRST_SEGMENT_CHARS = 2  # ...except the very first one: "Thanks." can start playing straight away
_DONE_STR = r'"{key}"\s*:\s*"((?:[^"\\]|\\.)*)"\s*[,}}]'  # a complete string member inside raw JSON


def should_speak(corr: Correction | None, intent: str, turn: int, last_spoken_turn: int | None) -> tuple[bool, str]:
    """Returns (speak?, reason) - reason is shown in the UI so the behaviour is visible."""
    if corr is None:
        return False, ""
    if corr.severity != "major":
        return False, "minor - noted, not interrupting"
    if intent in QUIET_INTENTS:
        return False, f"learner is busy ({intent}) - noted for later"
    if last_spoken_turn is not None and turn - last_spoken_turn <= 1:
        return False, "corrected last turn too - giving the learner a break"
    return True, "spoken"


def correction_segments(corr: Correction) -> list[Segment]:
    segs = [Segment(f"A better way to say it: {corr.corrected}", "en", "correction")]
    if corr.explanation_hi:
        segs.append(Segment(corr.explanation_hi, "hi", "correction_why"))
    return segs


@dataclass
class CorrectionDecision:
    correction: Correction | None
    spoken: bool
    reason: str


# decides whether a (complete) correction is spoken, given the fields parsed before it
Decide = Callable[[Correction | None, dict], CorrectionDecision]

_STAGES = ["hindi_help", "say_it_in_english", "correction", "reply"]
_STREAMED = {"hindi_help": ("hi", "hindi_help"), "reply": ("en", "reply")}


class SegmentPlanner:
    """Feed it the FieldStream events; it returns segments, always in spoken order.

    A stage is spoken once it is complete AND every earlier stage is resolved (complete, or known to be
    absent because a later key has already started). Long text stages are cut at sentence ends so the
    first sentence of the reply goes to TTS while the model is still writing the second.
    """

    def __init__(self, decide: Decide):
        self.decide = decide
        self.fields: dict = {}
        self.started: set[str] = set()
        self._stage = 0          # index into _STAGES of the next stage to speak
        self._cut = 0            # chars of the current streamed stage already spoken
        self.segments: list[Segment] = []
        self.decision: CorrectionDecision | None = None
        self._early_spoken = False

    # -- events from jsonstream.FieldStream
    def on_event(self, kind: str, key: str, value) -> list[Segment]:
        if kind == "nested":
            if key == "correction" and self._current() == "correction":
                return self._emit(self._early_correction(value))
            return []
        if kind == "key":
            self.started.add(key)
        elif kind == "field":
            self.started.add(key)
            self.fields[key] = value
        elif kind == "partial" and key in _STREAMED and self._current() == key:
            return self._emit(self._partial(key, _s(value), final=False))
        return self._advance()

    def finish(self, data: dict) -> list[Segment]:
        """The model is done; `data` is the authoritative parsed reply. Speak whatever is left."""
        self.fields.update({k: v for k, v in data.items() if k not in self.fields})
        self.started.update(data)
        out = self._advance(final=True)
        return out

    # -- internals
    def _current(self) -> str | None:
        return _STAGES[self._stage] if self._stage < len(_STAGES) else None

    def _resolved(self, key: str) -> bool:
        if key in self.fields:
            return True
        later = _STAGES[_STAGES.index(key) + 1 :] + ["answer_hint", "review_result", "learner_facts", "level_estimate"]
        return any(k in self.started for k in later)

    def _advance(self, final: bool = False) -> list[Segment]:
        out: list[Segment] = []
        while (key := self._current()) is not None:
            if not (final or self._resolved(key)):
                break
            out += self._stage_segments(key)
            self._stage += 1
            self._cut = 0
        return self._emit(out)

    def _early_correction(self, raw: str) -> list[Segment]:
        """Speak "A better way to say it: ..." as soon as `corrected` is complete, before the model has
        written the Hindi explanation (saves ~0.3-0.4 s on correction turns)."""
        if self.decision is not None or self.fields.get("say_it_in_english"):
            return []
        got = {}
        for k in ("severity", "original", "corrected"):
            m = re.search(_DONE_STR.format(key=k), raw)
            if not m:
                return []
            got[k] = json.loads(f'"{m.group(1)}"')
        corr = TutorTurn.parse_correction({**got, "kind": "grammar"})
        d = self.decide(corr, self.fields)
        if not (d.spoken and d.correction):
            return []   # decide again (with kind/explanation) when the object is complete
        self.decision = d
        self._early_spoken = True
        return correction_segments(d.correction)[:1]

    def _stage_segments(self, key: str) -> list[Segment]:
        f = self.fields
        if key in _STREAMED:
            return self._partial(key, _s(f.get(key)), final=True)
        if key == "say_it_in_english":
            text = _s(f.get(key))
            return [Segment(f"In English, you can say: {text}", "en", "say_english")] if text else []
        # correction: decided once, with everything parsed before it
        corr = TutorTurn.parse_correction(f.get("correction"))
        if f.get("say_it_in_english") and _s(f.get("learner_language")).lower() != "english":
            corr = None  # Hindi/Hinglish turn: the English version is the feedback
        if self._early_spoken and corr:
            # the English half already went out early: keep that decision, add the Hindi why
            self.decision = CorrectionDecision(corr, True, self.decision.reason)
            return correction_segments(corr)[1:]
        self.decision = self.decide(corr, f)
        if self.decision.spoken and self.decision.correction and not _s(f.get("say_it_in_english")):
            return correction_segments(self.decision.correction)
        return []

    def _partial(self, key: str, text: str, final: bool) -> list[Segment]:
        lang, role = _STREAMED[key]
        rest = text[self._cut :]
        out: list[Segment] = []
        start = 0
        for m in _SENT_END.finditer(rest):
            piece = rest[start : m.end()].strip()
            if len(piece) >= (FIRST_SEGMENT_CHARS if not (self.segments or out) else MIN_SEGMENT_CHARS):
                out.append(Segment(piece, lang, role))
                start = m.end()
        if final and rest[start:].strip():
            out.append(Segment(rest[start:].strip(), lang, role))
            start = len(rest)
        self._cut += start
        return out

    def _emit(self, segs: list[Segment]) -> list[Segment]:
        self.segments += segs
        return segs

    @property
    def spoken_text(self) -> str:
        return " ".join(s.text for s in self.segments)


def build_segments(t: TutorTurn, speak_correction: bool) -> list[Segment]:
    """Non-streaming version (same order): used when a reply arrives in one piece."""
    segs: list[Segment] = []
    if t.hindi_help:
        segs.append(Segment(t.hindi_help, "hi", "hindi_help"))
    if t.say_it_in_english:
        segs.append(Segment(f"In English, you can say: {t.say_it_in_english}", "en", "say_english"))
    elif speak_correction and t.correction:
        segs += correction_segments(t.correction)
    segs.extend(Segment(s, "en", "reply") for s in split_sentences(t.reply))
    return segs
