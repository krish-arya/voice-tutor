"""End-of-session report.

The factual parts (mistakes, corrections, Hindi usage, level trajectory) are rendered straight
from session state, so they can't be hallucinated. The LLM only writes the parts that need
judgement: three practice items and the progress assessment. If the LLM call fails we still
produce a useful summary from heuristics.
"""
import asyncio
import json
import logging
import time
from collections import Counter

from .llm import LLMClient, LLMError
from .prompts import LEVEL_NAMES, topic_label
from .session import SessionState

log = logging.getLogger(__name__)

SUMMARY_PROMPT = """You are an English tutor writing feedback for a Hindi-speaking learner after a speaking session.
Base everything ONLY on the session data below. Be specific: refer to their actual sentences.

Session data:
{data}

Return JSON:
{{
 "practice": [ exactly 3 objects {{"title": "short name of the skill", "why": "1 sentence linking to their mistakes", "exercise": "1 concrete drill they can do in 5 minutes"}} ],
 "strengths": [ 1-3 short phrases about what they did well ],
 "assessment": "3-4 sentences in English: indicative level and progress during the session, honest but encouraging. Mention it is indicative only.",
 "encouragement_hi": "one short encouraging sentence in Hindi (Devanagari)"
}}"""


def _cell(t: str) -> str:
    return (t or "").replace("|", "\\|").replace("\n", " ").strip()


def _session_data(st: SessionState) -> dict:
    learner_lines = [m.content for m in st.history if m.role == "user"][-15:]
    return {
        "topics": [topic_label(t) for t in st.topics_visited],
        "learner_turns": st.learner_turns,
        "level_start": LEVEL_NAMES[st.proficiency.start_level],
        "level_end": LEVEL_NAMES[st.level],
        "level_changes": [{"turn": c.turn, "from": c.old, "to": c.new} for c in st.proficiency.changes],
        "mistakes": [
            {"said": m.said, "better": m.correction.corrected, "kind": m.correction.kind, "severity": m.correction.severity,
             "explanation_hi": m.correction.explanation_hi}
            for m in st.mistakes
        ],
        "warmup_from_last_session": [{"said": r["said"], "fixed": r["fixed"]} for r in st.review_results],
        "unclear_words": [w["word"] for w in st.pron.as_list()],
        "hindi_used": [{"said": h.said, "english": h.english} for h in st.hindi_uses],
        "learner_sentences": learner_lines,
    }


def _fallback(st: SessionState) -> dict:
    kinds = Counter(m.correction.kind for m in st.mistakes)
    practice = []
    if kinds.get("grammar"):
        ex = next(m for m in st.mistakes if m.correction.kind == "grammar")
        practice.append({"title": "Grammar patterns", "why": f"e.g. you said \"{ex.said}\".",
                         "exercise": f"Say \"{ex.correction.corrected}\" aloud 5 times, then make 3 new sentences with the same pattern."})
    if kinds.get("vocabulary"):
        ex = next(m for m in st.mistakes if m.correction.kind == "vocabulary")
        practice.append({"title": "Natural word choice", "why": f"e.g. \"{ex.said}\".",
                         "exercise": "Write 5 sentences using the better word, then say them aloud."})
    if st.hindi_uses:
        practice.append({"title": "Speaking without switching to Hindi", "why": "You switched to Hindi a few times.",
                         "exercise": "Take the English versions shown above and say each one 3 times."})
    defaults = [
        {"title": "Longer answers", "why": "Longer answers give you more practice.",
         "exercise": "Answer 'Tell me about your day' for one full minute without stopping."},
        {"title": "Past tense", "why": "Talking about experience needs past tense.",
         "exercise": "Describe what you did yesterday in 6 sentences."},
        {"title": "Asking questions", "why": "Conversations need questions too.",
         "exercise": "Prepare 5 questions you could ask an interviewer or a waiter."},
    ]
    for d in defaults:
        if len(practice) >= 3:
            break
        practice.append(d)
    return {
        "practice": practice[:3],
        "strengths": ["You completed the session"] if st.learner_turns else [],
        "assessment": f"Indicative level: {LEVEL_NAMES[st.level]} (automatic estimate, AI feedback was unavailable).",
        "encouragement_hi": "बहुत अच्छा! रोज़ थोड़ा-थोड़ा बोलने की प्रैक्टिस करते रहिए।",
    }


async def build_summary(st: SessionState, llm: LLMClient, timeout: float = 25) -> dict:
    data = _session_data(st)
    try:
        if st.learner_turns == 0:
            raise LLMError("no learner turns")
        fb = await asyncio.wait_for(
            llm.chat_json([{"role": "user", "content": SUMMARY_PROMPT.format(data=json.dumps(data, ensure_ascii=False, indent=1))}],
                          temperature=0.4, max_tokens=900),
            timeout=timeout,
        )
        if not isinstance(fb.get("practice"), list) or len(fb["practice"]) < 3:
            raise LLMError("summary missing practice items")
    except asyncio.CancelledError:
        raise
    except Exception as e:  # LLMError, timeout, bad shape -> heuristics
        log.warning("summary llm failed, using fallback: %r", e)
        fb = _fallback(st)

    return {"markdown": render_markdown(st, data, fb), "data": data, "feedback": fb}


def render_markdown(st: SessionState, data: dict, fb: dict) -> str:
    mins = max(1, round((time.time() - st.started_at) / 60))
    lines = [
        "# Session summary",
        "",
        f"**Topics:** {', '.join(data['topics'])} · **Your turns:** {st.learner_turns} · **Duration:** ~{mins} min",
        "",
        f"**Level (indicative):** {data['level_start']} → {data['level_end']}",
        "",
        "## Mistakes and corrections",
    ]
    if st.mistakes:
        lines += ["| # | You said | Better English | Why (Hindi) | Type |", "|---|---|---|---|---|"]
        for i, m in enumerate(st.mistakes, 1):
            c = m.correction
            lines.append(f"| {i} | {_cell(m.said)} | **{_cell(c.corrected)}** | {_cell(c.explanation_hi)} | {c.kind}, {c.severity} |")
    else:
        lines.append("No significant mistakes noticed in this session. Well done!")

    if st.review_results:
        fixed = sum(r["fixed"] for r in st.review_results)
        lines += ["", f"## Warm-up: mistakes from last time ({fixed}/{len(st.review_results)} fixed)",
                  "| Last time | Correct | Today you said | |", "|---|---|---|---|"]
        lines += [f"| {_cell(r['said'])} | **{_cell(r['corrected'])}** | {_cell(r['attempt'])} | {'✅ fixed' if r['fixed'] else '🔁 keep practising'} |"
                  for r in st.review_results]

    words = st.pron.as_list()
    if words:
        lines += ["", "## Words to practise saying",
                  "_Riya wasn't sure she heard these clearly (speech-recognition confidence, a rough guide, not an exact pronunciation score)._",
                  "", "| Word | Clarity | Practice | Sound to fix |", "|---|---|---|---|"]
        for w in words:
            done = "✅ said clearly" if w["passed"] else (f"{w['tries']} {'try' if w['tries'] == 1 else 'tries'}, keep going" if w["tries"] else "not practised yet")
            if w.get("score") is not None:
                done += f" (best {w['score']}/100)"
            lines.append(f"| {_cell(w['word'])} | {round(w['lowest'] * 100)}% | {done} | {_cell('' if w['passed'] else w.get('fix', ''))} |")

    if st.hindi_uses:
        lines += ["", "## When you switched to Hindi / Hinglish", "| You said | In English |", "|---|---|"]
        lines += [f"| {_cell(h.said)} | {_cell(h.english)} |" for h in st.hindi_uses]

    lines += ["", "## Three things to practise"]
    for i, p in enumerate(fb.get("practice", [])[:3], 1):
        lines.append(f"{i}. **{p.get('title', '')}**: {p.get('why', '')} *Try this:* {p.get('exercise', '')}")

    lines += ["", "## Progress assessment"]
    if fb.get("strengths"):
        lines.append("**What went well:** " + "; ".join(str(s) for s in fb["strengths"]))
        lines.append("")
    lines.append(str(fb.get("assessment", "")))
    if st.proficiency.changes:
        lines.append("")
        lines.append("Level changes during the session: " + ", ".join(
            f"turn {c.turn}: {LEVEL_NAMES[c.old]} → {LEVEL_NAMES[c.new]}" for c in st.proficiency.changes))
    if fb.get("encouragement_hi"):
        lines += ["", f"_{fb['encouragement_hi']}_"]
    return "\n".join(lines)
