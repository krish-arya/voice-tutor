# Asha: voice-based English tutor for Hindi speakers

Speak to Asha in English, Hindi or Hinglish. She keeps a role-play conversation going (job interview,
restaurant, introducing yourself, everyday chat) and corrects the mistakes that matter, explaining them
briefly in Hindi. She switches to Hindi when you're stuck, adapts her difficulty to your level, and
gives you a written summary at the end.

Two extras beyond the brief:
- **Pronunciation spotlight.** Words Asha didn't hear clearly are underlined in your message. Tap one
  to hear it slowly, say it again, and get a ✓ when it comes through clearly.
- **Mistake bank and warm-up.** Corrections are saved in your browser. The next session opens by
  asking you to retry last time's mistakes, and the report tracks your corrections across sessions.

- **Backend:** Python, FastAPI + WebSocket, asyncio
- **STT:** Deepgram Nova-3 (multilingual), with Groq Whisper as fallback
- **LLM:** OpenAI `gpt-5.4-mini` (reasoning off), falling back to `gpt-4.1-mini`, then Groq `gpt-oss-120b`
- **TTS:** edge-tts (Indian English + Hindi voices); Deepgram Aura optional for English
- **Client:** a single page in plain JS (mic capture, voice activity detection, playback queue)

---

## 1. Setup

Requires Python 3.11+ and Chrome or Edge (the mic, MediaRecorder and autoplay work best there).

```bash
python -m venv .venv
.venv\Scripts\activate          # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env            # then fill in the keys
python server.py                # -> http://127.0.0.1:8000
```

`.env` keys:

| Key | Needed for | Where to get it |
|---|---|---|
| `DEEPGRAM_API_KEY` | primary speech-to-text | console.deepgram.com (free credit) |
| `OPENAI_API_KEY` | the LLM | platform.openai.com (paid; a few dollars lasts a long time) |
| `GROQ_API_KEY` | Whisper STT fallback, and LLM backup | console.groq.com (free tier) |

Either Deepgram or Groq gives you working STT. For the LLM, either OpenAI or Groq works: with no
OpenAI key, Groq's free `gpt-oss-120b` becomes the main model (`LLM_PROVIDER` forces one; any other
OpenAI-compatible endpoint works via `LLM_BASE_URL` / `LLM_MODEL` / `LLM_API_KEY`). TTS needs no key, but with a Deepgram key Deepgram Aura
becomes the automatic backup voice for English. Other optional settings: `LLM_FALLBACK_MODEL`,
`LLM_REASONING_EFFORT` (default: lightest the model allows), `PRON_FLAG_BELOW` (default `0.70`), `TTS_ENGLISH_PROVIDER`.

Scripted evaluation against the real services: `python -m scripts.eval --voice` (see section 5).

### Using it
1. Pick a topic and a starting level (or "let Asha figure it out"), then press **Start speaking**.
2. **Click the mic (or press Space)** to talk and click again to send. Clicking while Asha is talking interrupts her.
3. **Hands-free**: tick the box and just talk. Speaking over Asha interrupts her (barge-in).
4. **हिंदी में समझाओ** asks for a Hindi explanation; you can also just say "samajh nahi aaya".
5. Change topic by voice ("can we practise ordering food instead?") or with the menu.
6. **Underlined words** in your messages are words Asha didn't hear clearly. Tap one to practise it.
7. **End session** gives you the summary, which you can download as Markdown. Next time you start,
   Asha opens with a warm-up on your saved mistakes (the "Warm-up ready" card on the start screen;
   **Reset** clears it).

---

## 2. Architecture

```
 Browser (static/app.js, vad.js)                      Server (FastAPI, one TutorEngine per websocket)
 ─────────────────────────────────                    ──────────────────────────────────────────────
 mic ─► MediaRecorder ─► {audio, client_seq} ──WS──►  TurnManager.begin()  (cancels in-flight turn)
 VAD (hands-free / barge-in)                            │
 interrupt ─► {interrupt, turn_id, played} ──WS──►     ├─ STT   Deepgram nova-3 multi ─(fail)─► Groq Whisper
                                                        ├─ commit #1: learner message → history
 drop events unless client_seq == latest ◄──WS──        ├─ LLM   one JSON call: reply + correction + intent
 playback queue (mp3 per sentence)                      │        + language + facts + level estimate
   └─ fallback: browser speechSynthesis                 ├─ commit #2: mistakes, facts, level, topic, tutor msg
                                                        └─ TTS   per-sentence, parallel, delivered in order
                                                        every event passes engine.emit(): dropped if turn is stale
```

| File | Responsibility |
|---|---|
| `server.py` | HTTP + websocket, message validation, wiring |
| `tutor/engine.py` | the turn pipeline, commit points, emitting events |
| `tutor/turns.py` | turn ids, task cancellation, the stale check |
| `tutor/session.py` | conversation state: history, learner facts, mistakes, latencies |
| `tutor/prompts.py` | system prompt, topic scenarios, per-level speaking style |
| `tutor/schema.py` | the LLM's JSON contract + defensive parsing |
| `tutor/corrections.py` | which corrections are spoken, and how a turn's audio is assembled |
| `tutor/proficiency.py` | running level estimate |
| `tutor/summary.py` | end-of-session report |
| `tutor/pronunciation.py` | which low-confidence words to flag, and checking a practice attempt |
| `tutor/stt.py`, `tts.py`, `llm.py` | provider clients with timeouts, retries and fallbacks |
| `static/` | the client |

---

## 3. Models and services: what and why

| Job | Choice | Why |
|---|---|---|
| Speech-to-text | **Deepgram Nova-3, `language=multi`** | Handles Hindi↔English code-switching inside one utterance ("mera experience customer support mein hai"), which is how learners actually talk. Fast on short clips. |
| STT fallback | **Groq `whisper-large-v3-turbo`** | Free and good at Hindi. Used automatically if Deepgram errors or times out. Known Whisper silence hallucinations ("Thank you.") are filtered out. |
| LLM | **OpenAI `gpt-5.4-mini`**, reasoning effort `none` | ~1.4–2.2 s for a full JSON turn, solid Hindi/Hinglish, and well under a cent per turn. In a side-by-side on a tutor-style prompt it matched `gpt-4.1` on correction quality and beat `gpt-4o-mini` and `gpt-5.4-nano` (the nano model replied in Hinglish instead of English). It also follows persona details that gpt-oss kept missing (feminine Hindi forms). |
| LLM fallbacks | **`gpt-4.1-mini`, then Groq `gpt-oss-120b`** | Tried in order on a rate limit, an outage, a bad key or running out of OpenAI credit. During a live turn each attempt is capped at 7 s, so a stalled request moves on instead of leaving the learner waiting. Without an OpenAI key, Groq is the main provider (`gpt-oss-120b` → `gpt-oss-20b`); the project started there, but the free tier's 8k tokens/minute cap was easy to hit at ~2k tokens per turn. |
| TTS | **edge-tts: `en-IN-NeerjaNeural` + `hi-IN-SwaraNeural`** | Free neural voices. An Indian-English accent is easier for the target learner to follow, and the Hindi voice is from the same family so the switch isn't jarring. Speaking rate slows down at A1/A2. |
| TTS backup | Deepgram Aura (`aura-2-thalia-en`) | Used automatically for English when edge fails. After an edge failure, English goes straight to Aura for 60 s (a small circuit breaker), so every sentence doesn't pay for edge's retries. Aura has no Hindi voice, so Hindi stays on edge, and the browser's own voice is the last resort. `TTS_ENGLISH_PROVIDER=deepgram` makes Aura primary. |

**Why FastAPI + a custom page instead of Streamlit/Gradio:** interruption handling is the core of this
task. Streamlit reruns the whole script on every interaction and can't stop audio mid-sentence or keep
a socket open to cancel work. A websocket plus about 600 lines of plain JS gives real barge-in, and
playback stops instantly without waiting for a server round trip.

---

## 4. Design decisions

### 4.1 One LLM call per turn, structured output
Each turn makes a single JSON-mode call that returns the reply *and* the analysis: `correction`,
`intent` (answer / question / change_topic / confused / end), `learner_language`, `say_it_in_english`,
`hindi_help`, `learner_facts` and `level_estimate`. Two calls (one to analyse, one to reply) would add
roughly 0.5–1 s per turn, which a voice product can't afford. Parsing is defensive (`schema.py`):
code fences are stripped, enums clamped, and no-op "corrections" that only change punctuation are
dropped. Broken JSON gets one retry.

The trade-off is that JSON can't be streamed sentence by sentence into TTS. To reduce the gap, the
reply is split into sentences that are synthesised **in parallel** and delivered **in order**, so the
first sentence plays while the rest are still being generated.

### 4.2 Interruptions and stale responses (section E of the brief)
All three scenarios are handled:

| Scenario | What happens |
|---|---|
| **Learner talks over Asha** (mic click or hands-free VAD) | The client stops audio immediately (no round trip) and sends `interrupt{turn_id, played_segments}`. The server cancels any remaining TTS tasks and **rewrites the tutor's history entry to only the sentences the learner actually heard**, plus "[learner interrupted me here]", so the LLM doesn't assume they heard the rest. |
| **Learner changes the question while Asha is thinking** | The new utterance starts a new turn, which `task.cancel()`s the old one mid-STT/LLM. The first question stays in history unanswered, and the prompt tells the LLM to answer the latest message using the earlier one as context. |
| **Learner switches to Hindi/Hinglish mid-conversation** | Understood as usual. Asha says "In English, you can say: …" and answers the content. It's logged as a Hindi switch, not a mistake. |

**How stale output is prevented, in two independent layers:**
1. **Server:** `TurnManager` keeps a generation counter. Every event goes through
   `TutorEngine.emit(turn_id, …)`, which drops it unless `turn_id` is still current. Cancelling
   the task also stops the network calls themselves, so no tokens or audio are wasted.
2. **Client:** every submission carries `client_seq`, which the server echoes on every event of that
   turn. The client ignores any event whose `client_seq` isn't its latest. An interrupt bumps
   `client_seq` too, so audio already in flight on the socket is never played.

**Consistency under cancellation:** state is changed only at two commit points, and never across an
`await`. Cancelled during STT, nothing is committed. Cancelled during the LLM, only the learner's
message is kept. After the LLM, the analysis and tutor message are committed together, so a cancelled
turn can never leave half-written state.

### 4.3 Conversational memory
- A **rolling window** of the last 16 messages goes to the LLM verbatim.
- **Learner facts** (name, target job, experience, food preferences…) are extracted by the LLM each
  turn and stored as key/values. They're injected into the system prompt, so they survive after the
  turn that mentioned them scrolls out of the window. The panel on the right shows them live.
- Topic changes are recorded as notes in the history and as a list of visited topics.

### 4.4 Correcting without killing the conversation
The LLM picks **at most one** mistake per turn and rates it minor or major. The policy in
`corrections.py` then decides whether it is *spoken*:
- minor → shown on screen only
- learner is confused / asking a question / changing topic → shown only (don't pile on)
- a correction was already spoken last turn → shown only (give them a break)
- otherwise → spoken: a one-line Hindi explanation, then "A better way to say it: …"

Every correction, spoken or not, goes into the summary. The UI shows *why* a correction wasn't spoken.

### 4.5 Adaptive difficulty
`proficiency.py` keeps a 1–5 score (A1–C1). Each learner turn blends the LLM's estimate for that
message (65%) with simple heuristics (answer length, Hindi usage, major errors), using an exponential
moving average. The **discrete level** only changes once the score has been past the boundary for two
turns in a row. This stops it flip-flopping, and one lucky sentence doesn't promote anyone. A level
change:
- rebuilds the system prompt with that level's style: vocabulary, maximum sentence length, and
  question type (yes/no → wh- → opinions → hypotheticals → justify/persuade)
- changes the TTS speed (slower at A1/A2)
- shows a visible "Level up: A2 → B1 …" event in the conversation (requirement D)

### 4.6 Session summary
The factual parts (mistakes table, corrected sentences with Hindi explanations, Hindi switches, level
trajectory) are rendered **directly from session state**, so they can't be hallucinated. The LLM
writes only the judgement parts: three specific practice items tied to the learner's actual errors,
strengths, and an indicative assessment. If that call fails, a heuristic fallback still produces all
sections.

### 4.7 Error handling
| Failure | Behaviour |
|---|---|
| Recording empty / too short / silence | Rejected on the client and the server, with "I didn't catch that…" and nothing committed |
| Deepgram error/timeout | Falls back to Groq Whisper automatically |
| LLM timeout / 5xx | One retry, then the next route (main → fallback model → Groq); a live turn caps each attempt at 7 s. If every route fails, a friendly error. The learner's message is kept, so speaking again just works |
| LLM rate limit / out of credit (429) / bad key | Switch to the next route; if every route is rate-limited, wait for `retry-after` (≤ 6 s) once |
| Invalid JSON from the LLM | Groq can reject bad JSON server-side (`json_validate_failed`). The rejected text is recovered from the error if possible; otherwise retry once without JSON mode. If the model answers in plain prose twice, the prose is used as the reply and that turn's analysis is skipped |
| TTS failure | edge retried (6 s per attempt), then Deepgram Aura for English, then the browser's own speech synthesis |
| Missing API keys | Shown on the start screen and in error messages |
| Bad websocket message / audio over 6 MB | Error event; the session stays alive |
| Socket closes mid-turn | Running turn is cancelled |

### 4.8 Pronunciation spotlight
Deepgram returns a confidence score for every word. When a learner says a word Deepgram is unsure
about, that is often a pronunciation problem (or mumbling or noise). `pronunciation.py` flags at most
three such words per message. It skips Hindi words, very short words and very common words, whose low
scores are mostly noise. The threshold is 0.70, adjustable with `PRON_FLAG_BELOW`.

- The flagged words are underlined in the learner's bubble. Tapping one opens a small practice
  sheet. Asha says the word twice at -35% speed (cached after the first time).
- **Say it** records just that word (max 3.5 s) and sends it through the same STT. It passes if the
  target word comes back with confidence ≥ 0.80.
- These requests run **beside** the conversation, not as turns. They never cancel or delay Asha's
  reply, and the stale-response logic is untouched.
- The report gets a "Words to practise saying" table, with how clearly each word was heard and
  whether the learner later said it clearly.

This is deliberately worded as "Asha wasn't sure she heard this clearly", **not** as a pronunciation
score. STT confidence is a proxy: no phonemes are compared, and a noisy room lowers it too. With
the Whisper fallback there are no per-word scores, so nothing is flagged.

### 4.9 Mistake bank and warm-up (memory across sessions)
- Every correction is saved in the browser's `localStorage` **when it happens**, so closing the tab
  mid-session loses nothing. Repeating an old mistake marks it unfixed again.
- On **Start**, the client sends up to two unfixed mistakes, serious ones and the most recent first,
  with the `start` message. The server sanitises them, since this is user-controlled storage.
- Asha opens with "Last time you said …, can you say it correctly now?". While a warm-up item is
  pending, the system prompt gets a short warm-up section, and the LLM returns
  `review_result: fixed | not_yet` in the same single JSON call. If it leaves the field out, a token
  overlap check decides. Asha praises the learner, or says the correct sentence once, then moves on
  to the next item or into the scenario.
- On a warm-up turn the regular correction is shown, not spoken, so the learner doesn't hear the
  same fix twice.
- The report adds "Warm-up: mistakes from last time (x/y fixed)". The client draws a
  corrections-per-session chart and tiles for fixed / still in the bank / words now said clearly.

No account or database is needed for this. The trade-off is that the bank is per browser.

---

## 5. Evaluation

`python -m scripts.eval --voice` runs one continuous session against the real services. Each learner
line is synthesised with a *different* voice and pushed through Deepgram, so the whole voice loop is
measured. Cases:

1. Basic grammar mistake: *"Yesterday I go to the office and I meet my manager for discuss my project."*
2. Word-choice mistake: *"…the salary was very less."*
3. Hinglish: *"Actually mera experience customer support mein hai, maine teen saal kaam kiya hai."*
4. Doesn't understand: *"Sorry, I did not understand. Aap kya puchh rahe ho? Samajh nahi aaya."*
5. Topic change: *"Can we stop the interview now? I want to practise ordering food at a restaurant."*
6. Correct sentence, which should **not** be corrected out loud
7. Memory: *"…do you remember what work experience I told you about?"*
8. Interruption: a second question sent 150 ms after the first; the first answer must never be delivered

Each case is checked automatically, and `eval/results.md` gets the full transcript and latency averages.

### Results

Run on 10 Dec 2026 in `--voice` mode (learner TTS → Deepgram → gpt-5.4-mini → TTS), over a home
connection in India:

- Test cases handled correctly: **8/8**
- Average latency: STT **1934 ms**, LLM **1753 ms**, end of learner speech → first tutor audio
  **6289 ms** (min 4920, max 7290)
- The same eval on Groq `gpt-oss-120b` also passed 8/8 with a faster LLM step (1172 ms, first audio
  5257 ms). OpenAI is ~0.6 s slower per turn but has no 8k tokens/minute cap and follows the prompt
  more closely, so it is the default.
- What else came up while getting there:
  - **A slow request.** One OpenAI call took 12.9 s (every other call was under 2.6 s). That led to
    the 7 s per-attempt cap for live turns, after which the next route answers.
  - **Correcting the transcript instead of the learner.** Deepgram heard "lassi" as "lussy", and the
    model corrected it out loud as a vocabulary mistake (case 6 failed). The prompt now says the
    learner spoke and only a transcript is visible, so spelling and oddly transcribed Indian words
    are never corrected. The next run passed.
  - **Rate limits and broken JSON (on Groq).** Earlier runs failed cases 7 and 8. Groq's
    8k-tokens/minute cap was hit, and gpt-oss sometimes answered in plain prose, which Groq rejects
    as invalid JSON. Both are handled (section 4.7).
  - **Unreliable voice service.** On this connection, edge-tts drops connections now and then. One
    earlier run had a 19.9 s first-audio outlier while edge hung until its timeout. The 6 s timeout
    plus the Aura backup brought the worst case down to 6.9 s.
  - **Case 4 (confused).** On gpt-oss the Hindi help sometimes used the masculine form ("पूछ रहा
    हूँ") even though the prompt says Asha is female. gpt-5.4-mini gets it right ("पूछ रही हूँ").
  - **Case 2.** "very less" was rated a *minor* mistake, so it was shown but not spoken. That is
    the policy working as designed, though a teacher might call it major.
- Live end-to-end session over the real websocket (not part of the eval script). The warm-up item
  was judged fixed. The word-practice check for "analyst" passed at confidence 1.0, and the slow
  word audio arrived.
- Full report: [eval/results.md](eval/results.md)

### Limitations found
- **Turn-taking is not streaming.** STT runs on the finished recording and the LLM reply is not
  streamed, so latency is roughly STT + LLM + first-sentence TTS.
- **The energy VAD is basic.** In a noisy room hands-free mode can trigger on background noise, and
  the first ~150 ms of an utterance can be clipped. Push-to-talk is the reliable mode.
- **Echo:** barge-in relies on the browser's echo cancellation, so with speakers at high volume Asha
  can occasionally interrupt herself. Headphones fix it.
- **The level estimate is indicative.** It's based on a handful of short turns and an LLM's
  judgement, not a calibrated test.
- **STT "corrects" learners:** smart formatting sometimes fixes small grammar slips before the LLM
  sees them, so some errors are never detected.
- **Pronunciation feedback is a proxy.** It uses STT word confidence, not phoneme-level scoring.
  A clear-but-wrong pronunciation that STT still recognises won't be flagged, and noise can flag a
  word that was said fine. A real mispronunciation can also be "auto-corrected" by STT into the
  intended word.
- **Paid LLM.** OpenAI is the default and costs money (well under a cent per turn). When the credit
  runs out, the app quietly falls back to Groq's free tier, which allows 8k tokens per minute per
  model.
- **Most latency is network.** From this connection, Deepgram's REST endpoint takes ~1.5–2 s even
  for short clips, and edge-tts ~2 s for the first sentence.
- **State is in memory, per websocket.** Reloading the page loses the current session (the mistake
  bank survives, because it is saved as it happens). The bank is per browser, and clearing site data
  clears it.
- edge-tts is an unofficial endpoint. It works well, but it can change without notice (it already
  needed a version bump once during development).

### What I'd improve next
1. Streaming everywhere: Deepgram live websocket STT with endpointing, streaming LLM output split
   into reply and analysis, and sentence-level TTS as tokens arrive. That would bring the first audio
   to roughly 1 s.
2. A neural VAD (Silero in the browser via ONNX) for robust barge-in and no clipped starts.
3. Move the mistake bank server-side (SQLite + a learner id) so it follows the learner across
   devices, and schedule warm-up items with spaced repetition instead of "most recent first".
4. Real pronunciation scoring: forced alignment against the target word's phonemes (e.g. a
   wav2vec2 phoneme model) instead of STT confidence.
5. A labelled set of 50+ learner utterances to measure correction precision/recall and tune the
   minor/major policy.

---

## 6. AI tools used
This project was built with help from **Claude Code** (Anthropic) as a coding assistant, for
scaffolding, writing code, and debugging. Architecture and design decisions are described
above; I can explain, modify and debug any part of the code.
