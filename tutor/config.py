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


@dataclass(frozen=True)
class Settings:
    deepgram_api_key: str = field(default_factory=lambda: _env("DEEPGRAM_API_KEY"))
    groq_api_key: str = field(default_factory=lambda: _env("GROQ_API_KEY"))

    # LLM (any OpenAI compatible endpoint, groq by default)
    llm_base_url: str = field(default_factory=lambda: _env("LLM_BASE_URL", "https://api.groq.com/openai/v1"))
    llm_api_key: str = field(default_factory=lambda: _env("LLM_API_KEY") or _env("GROQ_API_KEY"))
    llm_model: str = field(default_factory=lambda: _env("LLM_MODEL", "openai/gpt-oss-120b"))
    # used when the main model is rate limited (groq's free-tier limits are per model)
    llm_fallback_model: str = field(default_factory=lambda: _env("LLM_FALLBACK_MODEL", "openai/gpt-oss-20b"))
    # gpt-oss models think before answering; "low" keeps a voice turn fast (ignored by other models)
    llm_reasoning_effort: str = field(default_factory=lambda: _env("LLM_REASONING_EFFORT", "low"))

    # STT
    deepgram_stt_model: str = field(default_factory=lambda: _env("DEEPGRAM_STT_MODEL", "nova-3"))
    deepgram_stt_language: str = field(default_factory=lambda: _env("DEEPGRAM_STT_LANGUAGE", "multi"))
    whisper_model: str = field(default_factory=lambda: _env("WHISPER_MODEL", "whisper-large-v3-turbo"))

    # TTS
    tts_english_provider: str = field(default_factory=lambda: _env("TTS_ENGLISH_PROVIDER", "edge").lower())
    tts_voice_en: str = field(default_factory=lambda: _env("TTS_VOICE_EN", "en-IN-NeerjaNeural"))
    tts_voice_hi: str = field(default_factory=lambda: _env("TTS_VOICE_HI", "hi-IN-SwaraNeural"))
    deepgram_tts_model: str = field(default_factory=lambda: _env("DEEPGRAM_TTS_MODEL", "aura-2-thalia-en"))

    # timeouts (seconds)
    stt_timeout: float = field(default_factory=lambda: _float("STT_TIMEOUT", 15))
    llm_timeout: float = field(default_factory=lambda: _float("LLM_TIMEOUT", 20))
    tts_timeout: float = field(default_factory=lambda: _float("TTS_TIMEOUT", 6))  # one sentence takes ~1-1.5s; fail over fast

    # pronunciation spotlight: words deepgram heard with less confidence than this get flagged
    pron_flag_below: float = field(default_factory=lambda: _float("PRON_FLAG_BELOW", 0.70))

    # how many past messages go to the LLM (older turns are summarised via learner facts)
    history_messages: int = 16


settings = Settings()
