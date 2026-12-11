"""Pronunciation spotlight.

Two stages, cheap then careful:
  1. Spotting (every turn, free): Deepgram returns a confidence per word. A low score on an English
     word the learner clearly meant to say is usually a pronunciation problem (or mumbling / noise).
     flag_words() picks at most a few. This is only a hint, so the UI words it softly.
  2. Practising one word (on demand): the learner taps a flagged word, Riya says it slowly, the
     learner records just that word. Two judges then listen to the same audio, in parallel:
       * PronJudge: an audio-input model (gpt-audio) hears the recording, writes down the sounds it
         heard (IPA) and compares them with the standard ones: "v in vegetable sounded like w", plus
         a tip in Hindi. It is a model's judgement of the sounds, not forced-alignment phoneme scoring.
       * check_attempt(): Deepgram must recognise the target word at all.
     The word only passes when both agree. If the audio model is unavailable the STT check decides,
     as before.
"""
import asyncio
import base64
import json
import logging
import re
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

FLAG_BELOW = 0.70      # word confidence under this gets flagged
PASS_AT = 0.80         # retry passes if the target word comes back at least this confident
PASS_SCORE = 80        # ...or, with the audio model: its score must be at least this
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
        w = self.words.setdefault(key, {"word": key, "lowest": confidence, "times": 0, "tries": 0, "passed": False,
                                        "score": None, "fix": ""})
        w["times"] += 1
        w["lowest"] = min(w["lowest"], confidence)

    def attempt(self, key: str, ok: bool, score: int | None = None, fix: str = "") -> None:
        w = self.words.get(key)
        if w is None:  # only words Riya actually flagged belong in the report
            return
        w["tries"] += 1
        w["passed"] = w["passed"] or ok
        if score is not None:
            w["score"] = max(score, w["score"] or 0)
        if not ok and fix:
            w["fix"] = fix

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


def _flat(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s']", " ", text.lower()).split())


def mark_uncertain(text: str, words: list[Word], threshold: float = FLAG_BELOW) -> tuple[str, set[str]]:
    """The transcript as the LLM should see it: English words STT was unsure of get "(?)", e.g.
    "I want to work as a baiter(?)." (a Hindi speaker's w/v heard as b). The LLM is told to read
    those from context and never correct them. Also returns the uncertain words' keys.
    Same rule as the pronunciation underline, so what the learner sees and what the LLM sees agree."""
    if not words:
        return text, set()
    idx = {f["index"] for f in flag_words(words, threshold, limit=len(words))}
    if not idx or _flat(" ".join(w.word for w in words)) != _flat(text):
        return text, set()   # no doubts, or the words don't belong to this text: leave it as it is
    out = []
    for i, w in enumerate(words):
        if i in idx:
            m = re.match(r"^(.*?)([.,!?;:\"')]*)$", w.word)
            out.append(f"{m.group(1)}(?){m.group(2)}")
        else:
            out.append(w.word)
    return " ".join(out), {words[i].key for i in idx}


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


# ---------------------------------------------------------------------------- audio-model judge
# Tested on recordings of right and wrong versions ("vegetable"/"wegetable", "world"/"vorld", "comfortable"/
# "comfort table"): gpt-audio scored the wrong ones 40-70 and the right ones 85-90. Two things it needs:
#   * the standard IPA *given* to it. Asked to write it out itself, it mostly answered "please play the
#     recording" (10 of 12 tries) instead of listening.
#   * a second opinion: even then it sometimes acts as if there were no audio, and which recordings it does
#     that on depends on the system prompt. So two prompts run in parallel and the answers are pooled.
JUDGE_SYSTEMS = (
    """You are an English pronunciation examiner for Hindi-speaking learners. You receive a short audio
recording and you CAN hear it. Judge only the sounds in the recording. Never assume the speaker said the word
correctly: learners often substitute sounds (th->t/d, v->w, w->v, z->j, sh->s, short/long vowels, wrong stress,
an extra vowel before s- clusters as in "iskool"). A normal Indian-English accent is correct: only mark sounds
that change the word or make it hard to understand.""",
    """You are an English pronunciation examiner. You receive a short audio recording and you CAN hear it.
Judge only the sounds in the recording. Never assume the speaker said the word correctly; learners often
substitute sounds (th->t/d, v->w, z->j, short/long vowels, wrong stress, added vowels).
Accept a normal Indian-English accent as correct: only mark sounds that change the word or make it hard to understand.""",
)

JUDGE_USER = """Target word: "{word}"{ipa}.
1. Write the IPA of exactly what you hear.
2. Compare it with the standard, sound by sound.
Answer with JSON only:
{{"heard_ipa": "...", "heard_as": "the word/letters it sounded like", "score": 0-100,
 "issues": [{{"part": "letters in the word", "expected": "/sound/", "heard": "/sound/", "tip": "short how-to"}}],
 "tip_hi": "one short tip in simple Hindi (Devanagari), or '' if it was good"}}
issues: at most 2, the ones that matter most; [] if it was good."""

IPA_PROMPT = """Give the standard pronunciation of the English word "{word}" in IPA (General American or neutral
British, primary stress marked). Answer with JSON only: {{"ipa": "..."}}"""


class PronJudge:
    """Asks an audio-input model how one recorded word sounded. Never raises: None = no judgement."""

    def __init__(self, settings):
        self.model = settings.pron_model
        self.timeout = settings.pron_timeout
        self._client = None
        if settings.openai_api_key and self.model:
            from openai import AsyncOpenAI, DefaultAsyncHttpxClient
            import httpx
            self._client = AsyncOpenAI(api_key=settings.openai_api_key, max_retries=0, timeout=self.timeout,
                                       http_client=DefaultAsyncHttpxClient(limits=httpx.Limits(keepalive_expiry=120)))

    @property
    def enabled(self) -> bool:
        return self._client is not None

    async def judge(self, word: str, wav: bytes, ipa: str = "") -> dict | None:
        if not self._client:
            return None
        audio = base64.b64encode(wav).decode()
        user = JUDGE_USER.format(word=word, ipa=f" (standard: /{ipa.strip('/ ')}/)" if ipa else "")
        answers = await asyncio.gather(*(self._ask(system, user, audio) for system in JUDGE_SYSTEMS))
        got = [a for a in answers if a]
        if not got:
            return None
        worst = min(got, key=lambda a: a["score"])  # its issues explain the lower score
        return {**worst, "score": round(sum(a["score"] for a in got) / len(got)), "ipa": ipa, "opinions": len(got)}

    async def _ask(self, system: str, user: str, audio: str) -> dict | None:
        try:
            r = await asyncio.wait_for(self._client.chat.completions.create(
                model=self.model, modalities=["text"], temperature=0, max_completion_tokens=400,
                messages=[{"role": "system", "content": system},
                          {"role": "user", "content": [
                              {"type": "text", "text": user},
                              {"type": "input_audio", "input_audio": {"data": audio, "format": "wav"}}]}]),
                self.timeout)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("pron judge failed: %r", e)
            return None
        out = parse_judgement(r.choices[0].message.content or "")
        if out is None:
            log.info("pron judge gave no usable answer: %.80r", r.choices[0].message.content)
        return out


async def standard_ipa(llm, word: str) -> str:
    """The target word's IPA from the text model (~0.7 s; asked while Riya says the word, so it's ready)."""
    try:
        d = await asyncio.wait_for(llm.chat_json([{"role": "user", "content": IPA_PROMPT.format(word=word)}],
                                                 temperature=0, max_tokens=60), 6)
        return str(d.get("ipa") or "").strip().strip("/ ")[:40]
    except asyncio.CancelledError:
        raise
    except Exception as e:
        log.info("ipa lookup failed for %r: %r", word, e)
        return ""


def parse_judgement(text: str) -> dict | None:
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        d = json.loads(text[start:end + 1])
        score = max(0, min(100, int(float(d.get("score")))))
    except (ValueError, TypeError):
        return None
    issues = []
    for it in d.get("issues") or []:
        if isinstance(it, dict) and str(it.get("part") or "").strip():
            issues.append({k: str(it.get(k) or "").strip()[:80] for k in ("part", "expected", "heard", "tip")})
    return {"score": score, "heard_as": str(d.get("heard_as") or "").strip()[:40],
            "heard_ipa": str(d.get("heard_ipa") or "").strip()[:40],
            "issues": issues[:2], "tip_hi": str(d.get("tip_hi") or "").strip()[:200]}


def combine(stt_res: dict, judged: dict | None, pass_score: int = PASS_SCORE) -> dict:
    """One verdict from both judges. Passing needs the audio model's score AND Deepgram recognising the word."""
    if not judged:
        return {**stt_res, "judge": "stt"}
    recognised = stt_res["ok"] or stt_res.get("confidence") is not None
    ok = judged["score"] >= pass_score and recognised
    if ok:
        judged = {**judged, "issues": [], "tip_hi": ""}  # passed: don't nag about leftovers
    return {**stt_res, **judged, "ok": ok, "judge": "audio"}
