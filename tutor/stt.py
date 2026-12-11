"""Speech to text.

Deepgram nova-3 (language=multi) is primary: it is fast on short clips and handles
Hindi/English code-switching in one utterance, which is exactly how Hinglish speakers talk.
Groq Whisper is the fallback if Deepgram is down / not configured.
"""
import asyncio
import logging
import re
from dataclasses import dataclass, field

import httpx
from openai import AsyncOpenAI

from .config import Settings
from .pronunciation import Word

log = logging.getLogger(__name__)

DEEPGRAM_URL = "https://api.deepgram.com/v1/listen"
MIN_AUDIO_BYTES = 1500  # a few hundred ms of opus; anything smaller is a misclick
MIN_DURATION_MS = 350

# whisper likes to "hear" these in silence / background noise
_HALLUCINATIONS = {
    "thank you", "thanks for watching", "thank you for watching", "you", "bye",
    "subtitles by the amara.org community", "please subscribe", ".",
}

WHISPER_PROMPT = (
    "A Hindi-speaking learner practising spoken English. They may speak English, "
    "Hindi, or Hinglish, e.g. 'Mera naam Rahul hai and I work in sales.'"
)


class STTError(Exception):
    """Transcription failed on every provider."""


class NoSpeechError(STTError):
    """Audio was empty / too short / only noise."""


@dataclass
class Transcript:
    text: str
    language: str | None
    provider: str
    words: list[Word] = field(default_factory=list)  # deepgram only: per-word confidence


def _clean_mime(mime: str | None) -> str:
    return (mime or "audio/webm").split(";")[0].strip() or "audio/webm"


def _is_noise(text: str) -> bool:
    norm = re.sub(r"[^\w\s.]", "", text.lower()).strip(" .")
    return not norm or norm in _HALLUCINATIONS


class SpeechToText:
    def __init__(self, settings: Settings, http: httpx.AsyncClient | None = None):
        self.s = settings
        self._http = http or httpx.AsyncClient(timeout=settings.stt_timeout)
        self._groq = (
            AsyncOpenAI(api_key=settings.groq_api_key, base_url="https://api.groq.com/openai/v1",
                        timeout=settings.stt_timeout, max_retries=0)
            if settings.groq_api_key else None
        )

    @property
    def available(self) -> bool:
        return bool(self.s.deepgram_api_key or self._groq)

    async def transcribe(self, audio: bytes, mime: str | None = None, duration_ms: int | None = None,
                         keyterms: list[str] | None = None) -> Transcript:
        """keyterms: words likely in this scenario (prompts.TOPIC_KEYTERMS), so they win over sound-alikes."""
        if not audio or len(audio) < MIN_AUDIO_BYTES or (duration_ms is not None and duration_ms < MIN_DURATION_MS):
            raise NoSpeechError("recording too short")

        providers = []
        if self.s.deepgram_api_key:
            providers.append(("deepgram", self._deepgram))
        if self._groq:
            providers.append(("whisper", self._whisper))
        if not providers:
            raise STTError("No speech-to-text provider configured (set DEEPGRAM_API_KEY or GROQ_API_KEY)")

        errors = []
        for name, fn in providers:
            try:
                t = await asyncio.wait_for(fn(audio, _clean_mime(mime), keyterms or []), timeout=self.s.stt_timeout)
            except (asyncio.CancelledError, NoSpeechError):
                raise
            except Exception as e:  # network, 5xx, timeout, bad json -> try next provider
                log.warning("stt provider %s failed: %r", name, e)
                errors.append(f"{name}: {type(e).__name__}")
                continue
            if _is_noise(t.text):
                raise NoSpeechError("no speech detected")
            return t
        raise STTError("speech-to-text failed (" + ", ".join(errors) + ")")

    async def _deepgram(self, audio: bytes, mime: str, keyterms: list[str]) -> Transcript:
        # no smart_format: it writes spoken prices as US dollars ("two ninety nine" -> "$2.99" when the
        # learner meant Rs 299), which then gets "corrected". Numbers stay as words; the LLM reads them fine.
        params = {
            "model": self.s.deepgram_stt_model,
            "language": self.s.deepgram_stt_language,
            "punctuate": "true",
        }
        if keyterms:
            params["keyterm"] = keyterms  # sent as repeated ?keyterm=...
        r = await self._http.post(
            DEEPGRAM_URL,
            params=params,
            headers={"Authorization": f"Token {self.s.deepgram_api_key}", "Content-Type": mime},
            content=audio,
        )
        r.raise_for_status()
        channel = r.json()["results"]["channels"][0]
        alt = channel["alternatives"][0]
        langs = alt.get("languages") or []
        language = langs[0] if langs else channel.get("detected_language")
        words = [
            Word(w.get("punctuated_word") or w.get("word") or "", float(w.get("confidence") or 0), w.get("language"))
            for w in alt.get("words") or []
        ]
        return Transcript(text=(alt.get("transcript") or "").strip(), language=language, provider="deepgram",
                          words=[w for w in words if w.word])

    async def _whisper(self, audio: bytes, mime: str, keyterms: list[str]) -> Transcript:
        ext = mime.split("/")[-1] or "webm"
        resp = await self._groq.audio.transcriptions.create(
            file=(f"speech.{ext}", audio, mime),
            model=self.s.whisper_model,
            response_format="verbose_json",
            prompt=WHISPER_PROMPT + (f" Words that may come up: {', '.join(keyterms)}." if keyterms else ""),
            temperature=0,
        )
        return Transcript(text=(resp.text or "").strip(), language=getattr(resp, "language", None), provider="whisper")
