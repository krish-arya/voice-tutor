"""All per-learner conversation state lives here (one SessionState per websocket).

Memory has two layers:
  * a rolling window of recent messages that goes to the LLM verbatim
  * `facts`: small key/value notes the LLM extracts (name, target job, food preference...). These
    are injected into the system prompt, so details survive even after the turn that mentioned
    them has scrolled out of the window.
"""
import time
import uuid
from dataclasses import dataclass, field

from .pronunciation import PronunciationLog
from .proficiency import ProficiencyTracker
from .schema import Correction

MAX_FACTS = 20


@dataclass
class Message:
    role: str  # user | assistant | system
    content: str
    turn_id: int
    interrupted: bool = False
    segments: list[str] = field(default_factory=list)  # assistant only: what was meant to be spoken


@dataclass
class MistakeRecord:
    turn_id: int
    said: str
    correction: Correction
    spoken: bool


@dataclass
class HindiUse:
    turn_id: int
    said: str
    english: str


@dataclass
class ReviewItem:
    """A mistake from an earlier session (sent by the browser's mistake bank) to retry as a warm-up."""
    id: str
    said: str
    corrected: str
    explanation_hi: str = ""


@dataclass
class SessionState:
    topic: str
    proficiency: ProficiencyTracker
    session_id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    started_at: float = field(default_factory=time.time)
    history: list[Message] = field(default_factory=list)
    facts: dict[str, str] = field(default_factory=dict)
    mistakes: list[MistakeRecord] = field(default_factory=list)
    hindi_uses: list[HindiUse] = field(default_factory=list)
    topics_visited: list[str] = field(default_factory=list)
    latencies: list[dict] = field(default_factory=list)
    pron: PronunciationLog = field(default_factory=PronunciationLog)
    review_queue: list[ReviewItem] = field(default_factory=list)   # warm-up items still to ask
    review_results: list[dict] = field(default_factory=list)
    learner_turns: int = 0
    last_spoken_correction_turn: int | None = None

    def __post_init__(self):
        self.topics_visited.append(self.topic)

    @property
    def level(self) -> int:
        return self.proficiency.level

    # ---- history -------------------------------------------------------
    def add_user(self, text: str, turn_id: int) -> None:
        self.history.append(Message("user", text, turn_id))
        self.learner_turns += 1

    def add_assistant(self, text: str, turn_id: int, segments: list[str]) -> None:
        self.history.append(Message("assistant", text, turn_id, segments=segments))

    def add_note(self, text: str, turn_id: int) -> None:
        self.history.append(Message("system", text, turn_id))

    def mark_interrupted(self, turn_id: int, played_segments: int) -> bool:
        """Learner barged in: keep only what they actually heard, so the LLM doesn't assume
        they heard the rest of its answer."""
        for m in reversed(self.history):
            if m.role == "assistant" and m.turn_id == turn_id:
                if m.interrupted:
                    return False
                heard = " ".join(m.segments[: max(0, played_segments)]).strip()
                m.content = (heard + " ..." if heard else "") + " [learner interrupted me here]"
                m.content = m.content.strip()
                m.interrupted = True
                return True
        return False

    def llm_messages(self, limit: int) -> list[dict]:
        recent = self.history[-limit:]
        return [{"role": m.role, "content": m.content} for m in recent]

    # ---- learner model -------------------------------------------------
    def merge_facts(self, new: dict[str, str]) -> dict[str, str]:
        added = {}
        for k, v in new.items():
            key = k.strip().lower().replace(" ", "_")
            if not key or (key not in self.facts and len(self.facts) >= MAX_FACTS):
                continue
            if self.facts.get(key) != v:
                self.facts[key] = v
                added[key] = v
        return added

    def set_topic(self, topic: str) -> None:
        self.topic = topic
        if not self.topics_visited or self.topics_visited[-1] != topic:
            self.topics_visited.append(topic)
