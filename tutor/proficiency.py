"""Running estimate of the learner's English level.

Two signals per learner turn:
  * the LLM's judgement of that single message (level_estimate, 1-5)
  * cheap heuristics from the transcript (length, Hindi usage, whether a major mistake was found)

They are blended and fed into an exponential moving average, so one great or one bad sentence
doesn't swing the level. The *discrete* level (what the prompt actually uses) only changes once
the score has moved clearly past the boundary (hysteresis) on two turns in a row, so the
tutor doesn't flip-flop between styles, or jump after one lucky sentence.

"Let Riya figure it out" (no starting level) is different: there is no level to protect yet, so the
first CALIBRATION_TURNS real answers move the score fast and the level follows it directly, without
announcing every step. After that the level found becomes the starting level, and the normal,
cautious rules apply.
"""
from dataclasses import dataclass, field

ALPHA = 0.35  # EMA weight of the newest observation
HYSTERESIS = 0.6  # score must be this far from current level to switch...
CONFIRM_TURNS = 2  # ...on this many consecutive updates
LLM_WEIGHT = 0.65
CALIBRATION_TURNS = 3
CALIBRATION_ALPHA = 0.6


@dataclass
class LevelChange:
    turn: int
    old: int
    new: int
    score: float
    reason: str


def heuristic_level(text: str, language: str, had_major_error: bool) -> float:
    words = len(text.split())
    # ~1 for a couple of words, ~4.5 for a 25+ word answer
    score = 1.0 + min(3.5, words / 7)
    if language == "hindi":
        score = 1.0
    elif language == "hinglish":
        score = min(score, 2.0)
    if had_major_error:
        score -= 0.7
    return max(1.0, min(5.0, score))


@dataclass
class ProficiencyTracker:
    score: float = 2.5
    level: int = 2
    start_level: int = 2
    observations: int = 0
    history: list[tuple[int, float, int]] = field(default_factory=list)  # (turn, score, level)
    changes: list[LevelChange] = field(default_factory=list)
    _streak: int = 0  # consecutive updates past the boundary, signed by direction
    auto: bool = False  # the learner let Riya find their level

    @property
    def calibrating(self) -> bool:
        return self.auto and self.observations < CALIBRATION_TURNS

    @classmethod
    def starting_at(cls, level: int | None) -> "ProficiencyTracker":
        if level is None:
            return cls(auto=True)  # speaks at A2 (simple, safe) until the first answers say otherwise
        level = max(1, min(5, int(level)))
        return cls(score=float(level), level=level, start_level=level)

    def update(self, turn: int, text: str, language: str, llm_estimate: float | None,
               had_major_error: bool) -> LevelChange | None:
        if len(text.split()) < 4 and llm_estimate is None and language == "english":
            self.history.append((turn, round(self.score, 2), self.level))
            return None  # "yes" / "ok" with no LLM opinion: nothing to learn
        h = heuristic_level(text, language, had_major_error)
        obs = h if llm_estimate is None else LLM_WEIGHT * llm_estimate + (1 - LLM_WEIGHT) * h
        # very short replies ("yes", "ok") carry almost no information about level
        alpha = ALPHA if len(text.split()) >= 4 else ALPHA / 3
        if self.calibrating:
            alpha = CALIBRATION_ALPHA if len(text.split()) >= 4 else CALIBRATION_ALPHA / 3
            self.score += alpha * (obs - self.score)
            self.observations += 1
            self.level = max(1, min(5, round(self.score)))  # follow directly, quietly
            if not self.calibrating:  # just finished: this is where the learner really starts
                self.start_level = self.level
            self.history.append((turn, round(self.score, 2), self.level))
            return None
        self.score += alpha * (obs - self.score)
        self.observations += 1

        change = None
        diff = self.score - self.level
        if abs(diff) >= HYSTERESIS:
            step = 1 if diff > 0 else -1
            self._streak = self._streak + step if self._streak * step > 0 else step
        else:
            self._streak = 0
        if abs(self._streak) >= CONFIRM_TURNS:
            new = max(1, min(5, round(self.score)))
            self._streak = 0
            if new != self.level:
                direction = "up" if new > self.level else "down"
                reason = (
                    "longer, more accurate answers" if direction == "up"
                    else "struggling: more mistakes / Hindi / very short answers"
                )
                change = LevelChange(turn, self.level, new, round(self.score, 2), reason)
                self.changes.append(change)
                self.level = new
        self.history.append((turn, round(self.score, 2), self.level))
        return change
