"""The structured reply we ask the LLM for on every turn, plus defensive parsing.

One LLM call per turn returns both the conversational reply and the "analysis" (correction,
language, intent, learner facts, level estimate). That is one round-trip instead of two,
which matters more for a voice product than anything else we could do here.
"""
import re
from dataclasses import dataclass, field

INTENTS = {"answer", "question", "change_topic", "confused", "end", "other"}
LANGS = {"english", "hindi", "hinglish"}
DEVANAGARI = re.compile(r"[ऀ-ॿ]")


@dataclass
class Correction:
    original: str
    corrected: str
    explanation_hi: str
    kind: str = "grammar"  # grammar | vocabulary
    severity: str = "minor"  # minor | major

    def to_dict(self) -> dict:
        return {
            "original": self.original,
            "corrected": self.corrected,
            "explanation_hi": self.explanation_hi,
            "kind": self.kind,
            "severity": self.severity,
        }


@dataclass
class AnswerHint:
    """On-screen help for answering Riya's question: what she asked, in Hindi, and how to begin."""
    meaning_hi: str
    starter: str

    def to_dict(self) -> dict:
        return {"meaning_hi": self.meaning_hi, "starter": self.starter}


@dataclass
class TutorTurn:
    reply: str
    intent: str = "answer"
    learner_language: str = "english"
    hindi_help: str = ""
    say_it_in_english: str = ""
    new_topic: str | None = None
    correction: Correction | None = None
    facts: dict[str, str] = field(default_factory=dict)
    level_estimate: float | None = None
    review_result: str | None = None  # warm-up turns only: "fixed" | "not_yet"
    hint: AnswerHint | None = None

    @staticmethod
    def parse_hint(h) -> AnswerHint | None:
        if not isinstance(h, dict):
            return None
        meaning, starter = _s(h.get("meaning_hi"))[:200], _s(h.get("starter"))[:120]
        return AnswerHint(meaning, starter) if (meaning or starter) else None

    @staticmethod
    def parse_correction(c) -> Correction | None:
        if not isinstance(c, dict):
            return None
        # "(?)" marks words STT was unsure of (see pronunciation.mark_uncertain); it is never shown
        orig, fixed = _unmark(_s(c.get("original"))), _unmark(_s(c.get("corrected")))
        if not (orig and fixed) or _norm(orig) == _norm(fixed):
            return None
        return Correction(
            original=orig,
            corrected=fixed,
            explanation_hi=_s(c.get("explanation_hi")),
            kind="vocabulary" if _s(c.get("kind")).lower().startswith("vocab") else "grammar",
            severity="major" if _s(c.get("severity")).lower() == "major" else "minor",
        )

    @classmethod
    def from_dict(cls, d: dict) -> "TutorTurn":
        reply = _s(d.get("reply"))
        if not reply:
            raise ValueError("LLM response has no reply")

        intent = _s(d.get("intent")).lower() or "answer"
        if intent not in INTENTS:
            intent = "other"
        lang = _s(d.get("learner_language")).lower() or "english"
        if lang not in LANGS:
            lang = "english"

        corr = cls.parse_correction(d.get("correction"))

        facts = {}
        if isinstance(d.get("learner_facts"), dict):
            facts = {str(k)[:40]: _s(v)[:120] for k, v in d["learner_facts"].items() if _s(v)}

        lvl = d.get("level_estimate")
        try:
            lvl = min(5.0, max(1.0, float(lvl))) if lvl is not None else None
        except (TypeError, ValueError):
            lvl = None

        review = _s(d.get("review_result")).lower().replace(" ", "_") or None
        if review not in (None, "fixed", "not_yet"):
            review = None

        return cls(
            reply=reply,
            intent=intent,
            learner_language=lang,
            hindi_help=_s(d.get("hindi_help")),
            say_it_in_english=_s(d.get("say_it_in_english")),
            new_topic=_s(d.get("new_topic")) or None,
            correction=corr,
            facts=facts,
            level_estimate=lvl,
            review_result=review,
            hint=cls.parse_hint(d.get("answer_hint")),
        )


def _s(v) -> str:
    if v is None or isinstance(v, (dict, list)):
        return ""
    return str(v).strip()


def _unmark(t: str) -> str:
    return t.replace("(?)", "")


def _norm(t: str) -> str:
    """Compare ignoring case/punctuation/spacing so we never 'correct' a comma."""
    return " ".join(re.sub(r"[^\w\s]", "", t.lower()).split())
