"""Pronunciation spotlight.

Deepgram returns a confidence per word. A low score on an English word the learner clearly meant
to say is usually a pronunciation problem (or mumbling / noise). It is NOT a real pronunciation
score (no phoneme alignment), so the UI words it softly: "Riya wasn't sure she heard these".

Flow:
  1. after each spoken turn, flag_words() picks at most a few low-confidence English words
  2. learner taps one -> Riya says it slowly
  3. learner records just that word -> check_attempt() transcribes it and passes if the word was
     recognised with decent confidence
"""
import re
from dataclasses import dataclass, field

FLAG_BELOW = 0.70      # word confidence under this gets flagged
PASS_AT = 0.80         # retry passes if the target word comes back at least this confident
MAX_FLAGS = 3
MIN_LEN = 3            # "a", "is", "to" are low-confidence all the time and not worth drilling

# very common words: when these come out low-confidence it is almost always noise, not the learner
_SKIP = {
    "the", "and", "you", "are", "was", "for", "but", "not", "with", "this", "that", "have", "has",
    "had", "his", "her", "she", "him", "its", "our", "they", "them", "then", "than", "what", "when",
    "who", "how", "why", "can", "did", "does", "will", "would", "could", "should", "yes", "okay",
    "umm", "hmm", "uh", "um", "yeah", "from", "your", "there", "their", "been", "were", "also",
}


def _norm(w: str) -> str:
    return re.sub(r"[^a-z']", "", w.lower()).strip("'")


@dataclass
class Word:
    word: str            # as displayed (punctuated)
    confidence: float
    language: str | None = None

    @property
    def key(self) -> str:
        return _norm(self.word)


@dataclass
class PronunciationLog:
    """Per-session record of flagged words and practice attempts (goes into the report)."""
    words: dict[str, dict] = field(default_factory=dict)

    def flag(self, key: str, confidence: float) -> None:
        w = self.words.setdefault(key, {"word": key, "lowest": confidence, "times": 0, "tries": 0, "passed": False})
        w["times"] += 1
        w["lowest"] = min(w["lowest"], confidence)

    def attempt(self, key: str, ok: bool) -> None:
        w = self.words.get(key)
        if w is None:  # only words Riya actually flagged belong in the report
            return
        w["tries"] += 1
        w["passed"] = w["passed"] or ok

    def as_list(self) -> list[dict]:
        return sorted(self.words.values(), key=lambda w: (w["passed"], w["lowest"]))


def flag_words(words: list[Word], threshold: float = FLAG_BELOW, limit: int = MAX_FLAGS) -> list[dict]:
    """Pick the words worth showing the learner. Returns [{index, word, key, confidence}]."""
    out = []
    seen = set()
    for i, w in enumerate(words):
        k = w.key
        if (len(k) < MIN_LEN or k in _SKIP or k in seen or w.confidence >= threshold
                or (w.language and not w.language.startswith("en"))):
            continue
        seen.add(k)
        out.append({"index": i, "word": w.word, "key": k, "confidence": round(w.confidence, 2)})
    out.sort(key=lambda f: f["confidence"])
    return sorted(out[:limit], key=lambda f: f["index"])


def check_attempt(target: str, heard_text: str, heard_words: list[Word], pass_at: float = PASS_AT) -> dict:
    """Did the learner's retry come back as the target word, clearly?"""
    key = _norm(target)
    match = next((w for w in heard_words if w.key == key), None)
    if match is None and not heard_words:
        # provider without word timings (whisper fallback): text match only
        ok = key in {_norm(t) for t in heard_text.split()}
        return {"ok": ok, "confidence": None, "heard": heard_text}
    if match is None:
        return {"ok": False, "confidence": None, "heard": heard_text}
    return {"ok": match.confidence >= pass_at, "confidence": round(match.confidence, 2), "heard": heard_text}
