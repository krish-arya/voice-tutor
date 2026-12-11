"""Runtime settings, read from env / .env once at startup."""
import os
from dataclasses import dataclass, field

from dotenv import load_dotenv

load_dotenv()


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


# provider -> (base url, main model, fallback model)
LLM_PROVIDERS = {
    "openai": ("https://api.openai.com/v1", "gpt-5.4-mini", "gpt-4.1-mini"),
    "groq": ("https://api.groq.com/openai/v1", "openai/gpt-oss-120b", "openai/gpt-oss-20b"),
}


def _provider() -> str:
    p = _env("LLM_PROVIDER").lower()
    if p in LLM_PROVIDERS:
        return p
    return "openai" if _env("OPENAI_API_KEY") else "groq"


def _provider_default(i: int) -> str:
    return LLM_PROVIDERS[_provider()][i]


@dataclass(frozen=True)
class Settings:
    deepgram_api_key: str = field(default_factory=lambda: _env("DEEPGRAM_API_KEY"))
    groq_api_key: str = field(default_factory=lambda: _env("GROQ_API_KEY"))
    openai_api_key: str = field(default_factory=lambda: _env("OPENAI_API_KEY"))

    # LLM: openai if OPENAI_API_KEY is set, else groq. LLM_BASE_URL + LLM_API_KEY = any OpenAI-compatible endpoint
    llm_provider: str = field(default_factory=_provider)
    llm_base_url: str = field(default_factory=lambda: _env("LLM_BASE_URL") or _provider_default(0))
    llm_api_key: str = field(default_factory=lambda: _env("LLM_API_KEY") or _env(f"{_provider().upper()}_API_KEY"))
    llm_model: str = field(default_factory=lambda: _env("LLM_MODEL") or _provider_default(1))
    # used when the main model is rate limited / failing
    llm_fallback_model: str = field(default_factory=lambda: _env("LLM_FALLBACK_MODEL") or _provider_default(2))
    # reasoning models think before answering; keep it minimal for a voice turn. empty = per-model default
    llm_reasoning_effort: str = field(default_factory=lambda: _env("LLM_REASONING_EFFORT"))
    # openai only, live turns only: "priority" processing measured ~0.7 s vs ~0.9 s first token. "" = standard
    llm_service_tier: str = field(default_factory=lambda: _env("LLM_SERVICE_TIER", "priority"))

    # STT
    deepgram_stt_model: str = field(default_factory=lambda: _env("DEEPGRAM_STT_MODEL", "nova-3"))
    deepgram_stt_language: str = field(default_factory=lambda: _env("DEEPGRAM_STT_LANGUAGE", "multi"))
    whisper_model: str = field(default_factory=lambda: _env("WHISPER_MODEL", "whisper-large-v3-turbo"))

    # TTS: English via deepgram aura (fastest), Hindi via openai (aura has no Hindi); edge is the fallback
    tts_english_provider: str = field(default_factory=lambda: _env("TTS_ENGLISH_PROVIDER", "deepgram").lower())
    tts_hindi_provider: str = field(default_factory=lambda: _env("TTS_HINDI_PROVIDER", "openai").lower())
    deepgram_tts_model: str = field(default_factory=lambda: _env("DEEPGRAM_TTS_MODEL", "aura-2-thalia-en"))
    openai_tts_model: str = field(default_factory=lambda: _env("OPENAI_TTS_MODEL", "gpt-4o-mini-tts"))
    openai_tts_voice: str = field(default_factory=lambda: _env("OPENAI_TTS_VOICE", "coral"))
    tts_voice_en: str = field(default_factory=lambda: _env("TTS_VOICE_EN", "en-IN-NeerjaNeural"))   # edge fallback
    tts_voice_hi: str = field(default_factory=lambda: _env("TTS_VOICE_HI", "hi-IN-SwaraNeural"))    # edge fallback
    # a short "Okay." / "Mm-hmm." the browser plays when the real reply is slow to start (0 = off)
    fillers: bool = field(default_factory=lambda: _env("FILLERS", "1") != "0")

    # timeouts (seconds)
    stt_timeout: float = field(default_factory=lambda: _float("STT_TIMEOUT", 15))
    llm_timeout: float = field(default_factory=lambda: _float("LLM_TIMEOUT", 20))
    # live turn: no first token after this long -> try the next LLM route (normal is ~0.8-1.5 s)
    llm_first_token_timeout: float = field(default_factory=lambda: _float("LLM_FIRST_TOKEN_TIMEOUT", 4.5))
    tts_timeout: float = field(default_factory=lambda: _float("TTS_TIMEOUT", 5))  # per chunk (first byte is ~0.5-1.5 s)

    # pronunciation spotlight: words deepgram heard with less confidence than this get flagged
    pron_flag_below: float = field(default_factory=lambda: _float("PRON_FLAG_BELOW", 0.70))
    # practising a word: an OpenAI audio-input model listens to the recording ("" = STT confidence only).
    # gpt-audio told good from bad sounds in testing; gpt-audio-mini did not (it passed "vorld" for "world")
    pron_model: str = field(default_factory=lambda: _env("PRON_MODEL", "gpt-audio"))
    pron_timeout: float = field(default_factory=lambda: _float("PRON_TIMEOUT", 8))

    # how many past messages go to the LLM (older turns are summarised via learner facts)
    history_messages: int = 16


settings = Settings()
