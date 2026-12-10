"""Decides which corrections are *spoken* and builds the spoken segments for a turn.

Every correction the LLM finds is logged (for the on-screen panel and the end-of-session
summary), but only some interrupt the conversation by being spoken. Talking over every small
slip is the fastest way to make a learner stop talking.
"""
from .schema import Correction, TutorTurn
from .tts import Segment, split_sentences

QUIET_INTENTS = {"confused", "change_topic", "question", "end"}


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


def build_segments(t: TutorTurn, speak_correction: bool) -> list[Segment]:
    """Order: Hindi help (if stuck) -> English version of their Hindi / correction -> reply."""
    segs: list[Segment] = []
    if t.hindi_help:
        segs.append(Segment(t.hindi_help, "hi"))
    if t.say_it_in_english:
        segs.append(Segment(f"In English, you can say: {t.say_it_in_english}", "en"))
    elif speak_correction and t.correction:
        if t.correction.explanation_hi:
            segs.append(Segment(t.correction.explanation_hi, "hi"))
        segs.append(Segment(f"A better way to say it: {t.correction.corrected}", "en"))
    segs.extend(Segment(s, "en") for s in split_sentences(t.reply))
    return segs
