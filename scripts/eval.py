"""Scripted evaluation against the real services.

    python -m scripts.eval              # text in -> real LLM -> real TTS
    python -m scripts.eval --voice      # learner lines are synthesised to audio first and go through real STT too
    python -m scripts.eval --no-tts     # LLM only (fastest)

Runs one continuous session (so memory and topic change are tested in context), checks each
case automatically, and writes eval/results.md + eval/results.json.
"""
import argparse
import asyncio
import json
import re
import statistics
import sys
import time
from pathlib import Path

import edge_tts

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tutor.config import settings  # noqa: E402
from tutor.engine import TutorEngine  # noqa: E402
from tutor.llm import LLMClient  # noqa: E402
from tutor.stt import SpeechToText  # noqa: E402
from tutor.tts import TextToSpeech  # noqa: E402

DEV = re.compile(r"[\u0900-\u097F]")
OUT = Path(__file__).resolve().parents[1] / "eval"


class NoTTS:
    async def synthesize(self, seg, rate="+0%"):
        return b""


def ev(events, type_):
    return [e for e in events if e["type"] == type_]


def tutor(events):
    t = ev(events, "tutor")
    return t[-1] if t else {}


# (id, category, utterance, check(events, engine) -> (ok, note))
CASES = [
    ("grammar", "Basic grammar mistake",
     "Yesterday I go to the office and I meet my manager for discuss my project.",
     lambda e, g: (bool(tutor(e).get("correction")), f"correction: {tutor(e).get('correction')}")),
    ("vocab", "Vocabulary / word choice",
     "I did my graduation in commerce, but in my first job the salary was very less.",
     lambda e, g: (bool(tutor(e).get("correction")) and "very less" not in (tutor(e).get("correction") or {}).get("corrected", ""),
                   f"correction: {tutor(e).get('correction')}")),
    ("hinglish", "Hindi-English mixed sentence",
     "Actually mera experience customer support mein hai, maine teen saal kaam kiya hai.",
     lambda e, g: (tutor(e).get("learner_language") in ("hindi", "hinglish") and bool(tutor(e).get("say_it_in_english"))
                   and not DEV.search(tutor(e).get("reply", "")),
                   f"lang={tutor(e).get('learner_language')} english_version={tutor(e).get('say_it_in_english')!r}")),
    ("confused", "Learner doesn't understand the explanation",
     "Sorry, I did not understand. Aap kya puchh rahe ho? Samajh nahi aaya.",
     lambda e, g: (tutor(e).get("intent") == "confused" and bool(DEV.search(tutor(e).get("hindi_help", ""))),
                   f"intent={tutor(e).get('intent')} hindi_help={tutor(e).get('hindi_help')!r}")),
    ("topic", "Learner changes the topic",
     "Can we stop the interview now? I want to practise ordering food at a restaurant.",
     lambda e, g: (g.state.topic == "restaurant", f"topic is now {g.state.topic!r}")),
    ("no_overcorrect", "Correct sentence is not corrected out loud",
     "I would like a vegetable biryani and a sweet lassi, please.",
     lambda e, g: (not (tutor(e).get("correction") or {}).get("spoken"), f"correction: {tutor(e).get('correction')}")),
    ("memory", "Remembers earlier details",
     "Before I order, do you remember what work experience I told you about?",
     lambda e, g: ("customer" in tutor(e).get("reply", "").lower() or "support" in tutor(e).get("reply", "").lower(),
                   f"facts={g.state.facts}")),
]


async def speak_as_learner(text: str) -> bytes:
    """Make learner audio for --voice mode (different voice from the tutor)."""
    for attempt in range(5):  # edge drops connections now and then; it's the test harness, just retry
        buf = bytearray()
        try:
            async for c in edge_tts.Communicate(text, "en-IN-PrabhatNeural").stream():
                if c["type"] == "audio":
                    buf.extend(c["data"])
            if buf:
                return bytes(buf)
        except Exception as e:
            print(f"   (learner voice attempt {attempt + 1} failed: {type(e).__name__})")
        await asyncio.sleep(0.5 * (attempt + 1))
    raise RuntimeError("could not synthesise learner audio")


async def run_case(eng: TutorEngine, sink: list, text: str, voice: bool, seq: int) -> list:
    start = len(sink)
    if voice:
        audio = await speak_as_learner(text)
        eng.submit_audio(audio, "audio/mpeg", 3000, client_seq=seq)
    else:
        eng.submit_text(text, client_seq=seq)
    await eng.turns.wait()
    return sink[start:]


async def main(args) -> int:
    sink: list[dict] = []

    async def send(p):
        p.pop("data", None)  # don't keep audio bytes in the report
        sink.append(p)

    tts = TextToSpeech(settings) if args.tts else NoTTS()
    eng = TutorEngine(send, LLMClient(settings), SpeechToText(settings), tts, settings)
    seq = 1
    await eng.start("job_interview", None, client_seq=seq)
    await eng.turns.wait()
    opening = tutor(sink).get("reply", "(no opening - is OPENAI_API_KEY or GROQ_API_KEY set?)")
    print("TUTOR:", opening)

    results = []
    for cid, cat, text, check in CASES:
        seq += 1
        events = await run_case(eng, sink, text, args.voice, seq)
        ok, note = check(events, eng)
        m = (ev(events, "metrics") or [{}])[-1]
        err = [x["message"] for x in ev(events, "error") + ev(events, "no_speech")]
        heard = (ev(events, "transcript") or [{}])[-1].get("text", "")
        t = tutor(events)
        results.append({"id": cid, "category": cat, "said": text, "heard": heard, "ok": bool(ok) and not err,
                        "note": note, "errors": err, "tutor": t, "metrics": m,
                        "level": eng.state.level, "level_changes": [e for e in events if e["type"] == "level_changed"]})
        print(f"[{'PASS' if ok and not err else 'FAIL'}] {cat}\n   learner: {heard or text}\n   tutor:   {t.get('reply')}\n   {note}\n")

    # interruption: learner changes the question while the first one is still being processed
    seq += 1
    start = len(sink)
    eng.submit_text("What dishes do you recommend here?", client_seq=seq)
    first_tid = eng.turns.current
    await asyncio.sleep(0.15)
    seq += 1
    eng.submit_text("Sorry, actually, is the paneer tikka very spicy?", client_seq=seq)
    await eng.turns.wait()
    events = sink[start:]
    stale = [e for e in events if e.get("turn_id") == first_tid and e["type"] in ("tutor", "audio")]
    t = tutor(events)
    r = t.get("reply", "").lower()
    ok = not stale and ("spic" in r or "paneer" in r)
    results.append({"id": "interrupt", "category": "Learner changes question mid-processing", "ok": bool(ok),
                    "said": "What dishes do you recommend here?  ->  (150ms later) Sorry, actually, is the paneer tikka very spicy?",
                    "heard": "", "note": f"stale tutor/audio events delivered: {len(stale)}; engine dropped {eng.dropped_events} stale events",
                    "errors": [], "tutor": t, "metrics": (ev(events, "metrics") or [{}])[-1], "level": eng.state.level, "level_changes": []})
    print(f"[{'PASS' if ok else 'FAIL'}] interruption\n   tutor: {t.get('reply')}\n")

    write_report(results, opening, eng, args)
    passed = sum(r["ok"] for r in results)
    print(f"{passed}/{len(results)} passed. Report: eval/results.md")
    return 0 if passed == len(results) else 1


def _avg(xs):
    xs = [x for x in xs if x is not None]
    return f"{statistics.mean(xs):.0f} ms (min {min(xs)}, max {max(xs)}, n={len(xs)})" if xs else "n/a"


def write_report(results, opening, eng, args):
    OUT.mkdir(exist_ok=True)
    (OUT / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    lat = [r["metrics"] for r in results]
    mode = "voice (TTS->STT->LLM->TTS)" if args.voice else ("text->LLM->TTS" if args.tts else "text->LLM")
    lines = [
        "# Evaluation results",
        "",
        f"Run: {time.strftime('%Y-%m-%d %H:%M')} · mode: {mode} · LLM: `{settings.llm_model}`"
        + (f" · STT: `{settings.deepgram_stt_model}` (Deepgram)" if args.voice and settings.deepgram_api_key else ""),
        "",
        f"**Passed: {sum(r['ok'] for r in results)}/{len(results)}**",
        "",
        "| Avg latency | |",
        "|---|---|",
        f"| Speech-to-text | {_avg([m.get('stt_ms') for m in lat])} |",
        f"| LLM | {_avg([m.get('llm_ms') for m in lat])} |",
        f"| End of learner speech → first tutor audio | {_avg([m.get('first_audio_ms') for m in lat])} |",
        "",
        f"Opening line: _{opening}_",
        "",
        "| # | Case | Result | Learner | Tutor reply | Check |",
        "|---|---|---|---|---|---|",
    ]
    for i, r in enumerate(results, 1):
        t = r["tutor"] or {}
        reply = " ".join(x for x in [t.get("hindi_help"), t.get("say_it_in_english") and f"[EN: {t['say_it_in_english']}]", t.get("reply")] if x)
        cell = lambda s: str(s).replace("|", "\\|").replace("\n", " ")  # noqa: E731
        lines.append(f"| {i} | {r['category']} | {'PASS' if r['ok'] else 'FAIL'} | {cell(r['heard'] or r['said'])} | {cell(reply)} | {cell(r['note'])}{' ERR: ' + cell(r['errors']) if r['errors'] else ''} |")
    changes = eng.state.proficiency.changes
    lines += ["", "Level trajectory: " + " → ".join(f"t{t}:{lvl}({s})" for t, s, lvl in eng.state.proficiency.history)]
    if changes:
        lines.append("Level changes: " + ", ".join(f"turn {c.turn}: {c.old}→{c.new}" for c in changes))
    (OUT / "results.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--voice", action="store_true", help="also run learner audio through real STT")
    ap.add_argument("--no-tts", dest="tts", action="store_false", help="skip TTS (LLM latency only)")
    sys.exit(asyncio.run(main(ap.parse_args())))
