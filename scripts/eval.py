"""Scripted evaluation against the real services, through the same streaming pipeline the browser uses.

    python -m scripts.eval              # text in -> real LLM -> real streaming TTS
    python -m scripts.eval --voice      # learner lines are synthesised, then streamed in real time through
                                        # live STT with hands-free VAD events (pause / resume / end)
    python -m scripts.eval --no-tts     # LLM only (fastest)

Runs one continuous session (so memory and topic change are tested in context), checks each case
automatically, and writes eval/results.md + eval/results.json.

Latency here is measured where the server can see it: from the learner's last speech frame to the
first audio byte leaving the server. The browser adds ~40-80 ms (network + playback buffer); the UI
shows the felt number per turn.
"""
import argparse
import array
import asyncio
import hashlib
import json
import re
import statistics
import sys
import tempfile
import time
from pathlib import Path

from openai import AsyncOpenAI

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tutor.config import settings  # noqa: E402
from tutor.engine import TutorEngine  # noqa: E402
from tutor.llm import LLMClient  # noqa: E402
from tutor.stt import SpeechToText  # noqa: E402
from tutor.tts import AudioChunk, TextToSpeech  # noqa: E402

DEV = re.compile(r"[\u0900-\u097F]")
OUT = Path(__file__).resolve().parents[1] / "eval"
CACHE = Path(tempfile.gettempdir()) / "tutor-eval-voices"
FRAME = 640  # 20 ms of 16 kHz s16le, what the browser worklet sends
SILENCE = bytes(FRAME)


class NoTTS:
    """--no-tts: every segment 'plays' as 1 ms of silence, so turns finish instantly."""

    async def stream(self, seg, speed=1.0):
        yield AudioChunk("pcm", b"\0\0" * 24, "none")

    async def synthesize(self, seg, speed=1.0):
        return "audio/wav", b""

    async def warm(self, speed=1.0):
        pass


def ev(events, type_):
    return [e for e in events if isinstance(e, dict) and e.get("type") == type_]


def tutor(events):
    t = ev(events, "tutor")
    return t[-1] if t else {}


def heard(events):
    return " ".join(e.get("text", "") for e in ev(events, "transcript"))


# (id, category, utterance, check(events, engine) -> (ok, note)). "||" marks a mid-sentence thinking pause.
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
    ("pause", "Learner pauses mid-sentence, then continues",
     "For dessert I want something cold, || maybe a mango kulfi.",
     lambda e, g: ("kulfi" in (heard(e) + " " + tutor(e).get("reply", "")).lower() and len(ev(e, "tutor")) == 1,
                   f"heard={heard(e)!r}; tutor events={len(ev(e, 'tutor'))}")),
    ("memory", "Remembers earlier details",
     "Before I order, do you remember what work experience I told you about?",
     lambda e, g: ("customer" in tutor(e).get("reply", "").lower() or "support" in tutor(e).get("reply", "").lower(),
                   f"facts={g.state.facts}")),
]


# ---------------------------------------------------------------------------------------------- learner voice
async def learner_pcm(oa: AsyncOpenAI, text: str) -> bytes:
    """16 kHz mono s16le of an Indian learner saying `text` (a different voice from Riya). Cached on disk."""
    CACHE.mkdir(exist_ok=True)
    f = CACHE / (hashlib.sha1(text.encode()).hexdigest()[:16] + ".pcm")
    if f.exists():
        return f.read_bytes()
    for attempt in range(4):
        try:
            r = await oa.audio.speech.create(
                model="gpt-4o-mini-tts", voice="ash", input=text, response_format="pcm",
                instructions="You are an Indian adult learning English. Speak at a natural, slightly hesitant pace "
                             "with an Indian accent. Pronounce Hindi words naturally.")
            pcm = resample_24k_to_16k(r.content)
            f.write_bytes(pcm)
            return pcm
        except Exception as e:  # the harness, not the product: just retry
            print(f"   (learner voice attempt {attempt + 1} failed: {type(e).__name__})")
            await asyncio.sleep(1 + attempt)
    raise RuntimeError("could not synthesise learner audio")


def resample_24k_to_16k(pcm: bytes) -> bytes:
    src = array.array("h", pcm[: len(pcm) // 2 * 2])
    n = len(src) * 2 // 3
    out = array.array("h", bytes(n * 2))
    for i in range(n):
        x = i * 1.5
        j = int(x)
        a = src[j]
        b = src[j + 1] if j + 1 < len(src) else a
        out[i] = int(a + (b - a) * (x - j))
    return out.tobytes()


def trim(pcm: bytes, thr: int = 300) -> bytes:
    """Cut leading/trailing silence so 'end of speech' is the real last word."""
    s = array.array("h", pcm)
    idx = [i for i in range(0, len(s), 160) if max(abs(v) for v in s[i:i + 160]) > thr]
    if not idx:
        return pcm
    return s[max(0, idx[0] - 800): idx[-1] + 160].tobytes()


class Harness:
    def __init__(self, voice: bool):
        self.sink: list = []
        self.oa = AsyncOpenAI(api_key=settings.openai_api_key) if voice else None

    async def send(self, p: dict):
        p.pop("data", None)  # don't keep audio bytes in the report
        p["_t"] = time.perf_counter()
        self.sink.append(p)

    async def send_bytes(self, b: bytes):
        self.sink.append(("audio", time.perf_counter(), len(b)))

    async def wait_turn(self, eng: TutorEngine, start: int, timeout: float = 40):
        end = time.time() + timeout
        while time.time() < end:
            await asyncio.sleep(0.05)
            new = self.sink[start:]
            if ev(new, "metrics") or ev(new, "no_speech") or ev(new, "error"):
                break
        await eng.turns.wait()

    async def speak(self, eng: TutorEngine, text: str, seq: int) -> float:
        """Stream the learner's voice like the browser does (hands-free). Returns the end-of-speech time."""
        parts = [trim(await learner_pcm(self.oa, p.strip())) for p in text.split("||")]
        eng.listen_start(seq)
        t_end = 0.0
        for k, pcm in enumerate(parts):
            if k:  # thinking pause: long enough for "pause" (speculation starts), short of "end"
                for i in range(25):
                    await eng.feed_audio(SILENCE)
                    if i == 9:
                        await eng.listen_pause(200)
                    await asyncio.sleep(0.02)
                eng.listen_resume()
            for i in range(0, len(pcm), FRAME):
                await eng.feed_audio(pcm[i:i + FRAME].ljust(FRAME, b"\0"))
                await asyncio.sleep(0.02)
            t_end = time.perf_counter()
        for i in range(45):  # 900 ms of quiet: pause at 200 ms, end at 900 ms (the browser VAD's timings)
            await eng.feed_audio(SILENCE)
            if i == 9:
                await eng.listen_pause(200)
            await asyncio.sleep(0.02)
        await eng.listen_end(900)
        return t_end


def first_audio_after(events, t0: float) -> int | None:
    t = next((x[1] for x in events if isinstance(x, tuple) and x[1] >= t0), None)
    return round((t - t0) * 1000) if t else None


async def main(args) -> int:
    h = Harness(args.voice)
    tts = TextToSpeech(settings) if args.tts else NoTTS()
    eng = TutorEngine(h.send, LLMClient(settings), SpeechToText(settings), tts, settings, send_bytes=h.send_bytes)
    seq = 1
    await eng.start("job_interview", None, client_seq=seq)
    await h.wait_turn(eng, 0)
    opening = tutor(h.sink).get("reply", "(no opening - is OPENAI_API_KEY set?)")
    print("TUTOR:", opening)
    await asyncio.sleep(1.0)

    results = []
    for cid, cat, text, check in CASES:
        seq += 1
        start = len(h.sink)
        if args.voice:
            t_end = await h.speak(eng, text, seq)
        else:
            t_end = time.perf_counter()
            eng.submit_text(text.replace("|| ", ""), client_seq=seq)
        await h.wait_turn(eng, start)
        events = h.sink[start:]
        ok, note = check(events, eng)
        m = dict((ev(events, "metrics") or [{}])[-1])
        m.pop("_t", None)
        m["first_audio_ms"] = first_audio_after(events, t_end)
        err = [x["message"] for x in ev(events, "error") + ev(events, "no_speech")]
        t = tutor(events)
        said = text.replace("|| ", "")
        results.append({"id": cid, "category": cat, "said": said, "heard": heard(events), "ok": bool(ok) and not err,
                        "note": note, "errors": err, "tutor": _clean(t), "metrics": m, "level": eng.state.level})
        print(f"[{'PASS' if ok and not err else 'FAIL'}] {cat}  ({m['first_audio_ms']} ms to first audio)\n"
              f"   learner: {heard(events) or said}\n   tutor:   {t.get('reply')}\n   {note}\n")
        await asyncio.sleep(0.5)

    results.append(await interrupt_processing(eng, h, seq + 1))
    results.append(await barge_in(eng, h, seq + 3))

    write_report(results, opening, eng, args)
    eng.close()
    await asyncio.sleep(0.2)
    passed = sum(r["ok"] for r in results)
    print(f"{passed}/{len(results)} passed. Report: eval/results.md")
    return 0 if passed == len(results) else 1


async def interrupt_processing(eng: TutorEngine, h: Harness, seq: int) -> dict:
    """The learner sends a new question while the first one is still being processed."""
    start = len(h.sink)
    eng.submit_text("What dishes do you recommend here?", client_seq=seq)
    first_tid = eng.turns.current
    await asyncio.sleep(0.15)
    eng.submit_text("Sorry, actually, is the paneer tikka very spicy?", client_seq=seq + 1)
    await h.wait_turn(eng, start)
    events = h.sink[start:]
    stale = [e for e in events if isinstance(e, dict) and e.get("turn_id") == first_tid and e["type"] in ("tutor", "segment")]
    t = tutor(events)
    r = t.get("reply", "").lower()
    ok = not stale and ("spic" in r or "paneer" in r)
    print(f"[{'PASS' if ok else 'FAIL'}] new question mid-processing\n   tutor: {t.get('reply')}\n")
    return {"id": "interrupt", "category": "Learner changes question mid-processing", "ok": bool(ok),
            "said": "What dishes do you recommend here?  ->  (150 ms later) Sorry, actually, is the paneer tikka very spicy?",
            "heard": "", "note": f"stale tutor/segment events delivered: {len(stale)}; engine dropped {eng.dropped_events} stale events",
            "errors": [], "tutor": _clean(t), "metrics": {}, "level": eng.state.level}


async def barge_in(eng: TutorEngine, h: Harness, seq: int) -> dict:
    """The learner talks over Riya: she stops, and her history only keeps what was actually heard."""
    start = len(h.sink)
    eng.submit_text("Can you tell me about three popular dishes on your menu, with a little detail on each?", client_seq=seq)
    tid = eng.turns.current
    for _ in range(200):  # wait until she is audibly speaking (a first segment finished)
        await asyncio.sleep(0.05)
        if ev(h.sink[start:], "segment_done"):
            break
    played = len(ev(h.sink[start:], "segment_done"))
    await eng.interrupt(tid, played)
    ack = (ev(h.sink[start:], "interrupt_ack") or [{}])[-1]
    await eng.turns.wait()
    last = next((m for m in reversed(eng.state.history) if m.role == "assistant"), None)
    after = [e for e in h.sink[start:] if isinstance(e, dict) and e.get("turn_id") == tid and e["_t"] > ack.get("_t", 1e18)
             and e["type"] in ("segment", "tutor")]
    ok = bool(ack) and not after and last is not None and "interrupt" in (last.content or "").lower()
    flags = {k: ack.get(k) for k in ("truncated", "cancelled_processing")}
    note = (f"played={played}; ack={flags}; events after stop={len(after)}; "
            f"history now: {(last.content if last else '')[:120]!r}")
    print(f"[{'PASS' if ok else 'FAIL'}] barge-in while speaking\n   {note}\n")
    return {"id": "barge_in", "category": "Learner talks over Riya", "ok": ok, "said": "(talks over the answer)",
            "heard": "", "note": note, "errors": [], "tutor": {}, "metrics": {}, "level": eng.state.level}


def _clean(t: dict) -> dict:
    return {k: v for k, v in t.items() if not k.startswith("_")}


def _avg(xs):
    xs = [x for x in xs if x is not None]
    if not xs:
        return "n/a"
    return f"{statistics.mean(xs):.0f} ms (median {statistics.median(xs):.0f}, min {min(xs)}, max {max(xs)}, n={len(xs)})"


def write_report(results, opening, eng, args):
    OUT.mkdir(exist_ok=True)
    (OUT / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    lat = [r["metrics"] for r in results if r["metrics"]]
    mode = "voice (streamed speech -> live STT -> LLM -> streaming TTS)" if args.voice else (
        "text -> LLM -> streaming TTS" if args.tts else "text -> LLM")
    rows = [
        ("End of learner speech → first audio byte out", [m.get("first_audio_ms") for m in lat]),
        ("LLM time to first token", [m.get("llm_first_token_ms") for m in lat]),
        ("TTS time to first byte", [m.get("tts_first_byte_ms") for m in lat]),
    ]
    if args.voice:
        rows.insert(1, ("Speech end → final transcript", [m.get("stt_final") for m in lat]))
    lines = [
        "# Evaluation results",
        "",
        f"Run: {time.strftime('%Y-%m-%d %H:%M')} · mode: {mode} · LLM: `{settings.llm_model}`"
        + (f" · TTS: Deepgram `{settings.deepgram_tts_model}` (en), OpenAI `{settings.openai_tts_model}` (hi)" if args.tts else ""),
        "",
        f"**Passed: {sum(r['ok'] for r in results)}/{len(results)}**",
        "",
        "| Latency | |",
        "|---|---|",
        *[f"| {name} | {_avg(xs)} |" for name, xs in rows],
        "",
        f"Opening line: _{opening}_",
        "",
        "| # | Case | Result | Learner | Tutor reply | First audio | Check |",
        "|---|---|---|---|---|---|---|",
    ]
    cell = lambda s: str(s).replace("|", "\\|").replace("\n", " ")  # noqa: E731
    for i, r in enumerate(results, 1):
        t = r["tutor"] or {}
        reply = " ".join(x for x in [t.get("hindi_help"), t.get("say_it_in_english") and f"[EN: {t['say_it_in_english']}]", t.get("reply")] if x)
        fa = r["metrics"].get("first_audio_ms")
        lines.append(f"| {i} | {r['category']} | {'PASS' if r['ok'] else 'FAIL'} | {cell(r['heard'] or r['said'])} | {cell(reply)} | "
                     f"{f'{fa} ms' if fa else ''} | {cell(r['note'])}{' ERR: ' + cell(r['errors']) if r['errors'] else ''} |")
    changes = eng.state.proficiency.changes
    lines += ["", "Level trajectory: " + " → ".join(f"t{t}:{lvl}({s})" for t, s, lvl in eng.state.proficiency.history)]
    if changes:
        lines.append("Level changes: " + ", ".join(f"turn {c.turn}: {c.old}→{c.new}" for c in changes))
    (OUT / "results.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--voice", action="store_true", help="stream learner audio through live STT (hands-free VAD events)")
    ap.add_argument("--no-tts", dest="tts", action="store_false", help="skip TTS (LLM latency only)")
    a = ap.parse_args()
    if a.voice and not a.tts:
        ap.error("--voice needs TTS (it measures time to first audio)")
    sys.exit(asyncio.run(main(a)))
