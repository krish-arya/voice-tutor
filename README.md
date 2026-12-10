# Riya: voice-based English tutor for Hindi speakers

Speak to Riya in English, Hindi or Hinglish. She keeps a role-play conversation going (10 situations:
job interview, restaurant, introducing yourself, everyday chat, doctor, shopping, travel, customer care,
office, bank) and corrects the mistakes that matter, explaining them
briefly in Hindi. She switches to Hindi when you're stuck, adapts her difficulty to your level, and
gives you a written summary at the end.

Two extras beyond the brief:
- **Pronunciation spotlight.** Words Riya didn't hear clearly are underlined in your message. Tap one
  to hear it slowly and say it again. An audio AI listens to the attempt and tells you which sound was
  off ("v sounded like w"), with a tip in Hindi.
- **Mistake bank and warm-up.** Corrections are saved in your browser. The next session opens by
  asking you to retry last time's mistakes, and the report tracks your corrections across sessions.

**About 2 s from the end of your sentence to Riya's voice** (1.7–2.4 s measured from India, see §5),
because every stage streams and the answer is prepared while you are still pausing.

- **Backend:** Python, FastAPI + one WebSocket per learner, asyncio
- **STT:** Deepgram Nova-3 multilingual, *live streaming*; REST (Deepgram, then Groq Whisper) as fallback
- **LLM:** OpenAI `gpt-5.4-mini` (reasoning off, priority tier, streamed), falling back to `gpt-4.1-mini`, then Groq `gpt-oss-120b`
- **TTS:** Deepgram Aura-2 over persistent websockets (English), OpenAI `gpt-4o-mini-tts` (Hindi), edge-tts and the browser's voice as fallbacks
- **Client:** React 19 + TypeScript + Vite, zustand, an AudioWorklet for the mic, Web Audio for gapless playback

---

## 1. Setup

Requires Python 3.11+, Node 20+, and Chrome or Edge.

```bash
python -m venv .venv
.venv\Scripts\activate          # macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env            # then fill in the keys

cd web && npm install && npm run build && cd ..
python server.py                # -> http://127.0.0.1:8000 (serves web/dist)
```

For UI work, run `npm run dev` in `web/` (http://127.0.0.1:5173, proxies `/ws` and `/config` to the
Python server).

`.env` keys:

| Key | Needed for | Where to get it |
|---|---|---|
| `DEEPGRAM_API_KEY` | live speech-to-text, English voice | console.deepgram.com (free credit) |
| `OPENAI_API_KEY` | the LLM, Hindi voice | platform.openai.com (paid; a few dollars lasts a long time) |
| `GROQ_API_KEY` | Whisper STT fallback, LLM backup | console.groq.com (free tier) |

Everything degrades instead of breaking: without Deepgram, STT goes over REST to Groq Whisper and
English TTS to OpenAI/edge; without OpenAI, Groq's `gpt-oss-120b` is the LLM and Hindi uses edge-tts.
All optional settings are listed in [.env.example](.env.example).

Scripted evaluation against the real services: `python -m scripts.eval --voice` (see §5).

### With Docker

```bash
cp .env.example .env            # fill in the keys
docker compose up --build       # -> http://localhost:8000
```

One image: Node builds the UI, a slim Python image serves it plus the API/websocket (~300 MB).

### Deployment (Vercel + Render)

The UI is static and goes on **Vercel**. The backend can't: Vercel functions can't hold the
long-lived websocket that carries the learner's audio in and Riya's voice out. It runs the same Docker
image on **Render** (any host with websockets works: Fly.io, Railway, a VM).

1. **Backend on Render:** New → Blueprint → this repo. [`render.yaml`](render.yaml) builds the Dockerfile in
   Singapore; paste the three API keys when asked. Note the URL, e.g. `https://voice-tutor-api.onrender.com`.
2. **UI on Vercel:** New Project → this repo, **Root Directory `web`** ([`web/vercel.json`](web/vercel.json)
   does the rest), environment variable `VITE_BACKEND_URL` = the Render URL.
3. **Lock the backend to the UI:** on Render set `ALLOWED_ORIGINS` to the Vercel URL(s), e.g.
   `https://voice-tutor.vercel.app,https://voice-tutor-*.vercel.app`. Websockets from any other site are
   refused, since every session spends API credit.

**No database.** Nothing needs one today: there are no accounts, a session's state lives in memory
for the life of its websocket, and the mistake bank is kept in the learner's browser. A database
(Postgres) becomes worth it with learner accounts, e.g. to keep the mistake bank across devices.

### Using it
1. Pick a situation and a starting level (or "let Riya figure it out"), then **Start talking**.
2. **Hands-free (default):** just talk and pause when you're done. Talking over Riya interrupts her.
3. **Tap to talk:** switch hands-free off, then tap the orb (or press Space) to start and stop.
4. **हिंदी में समझाओ** asks for a Hindi explanation; you can also just say "samajh nahi aaya".
5. Change the situation by voice ("can we practise ordering food instead?") or with the menu.
6. **Underlined words** are words Riya didn't hear clearly. Tap one to practise it.
7. The side panel shows your level, what Riya remembers about you, and where the time went in her
   last reply. **End & report** gives the summary.

---

## 2. Architecture

```
 Browser (React)                                       Server (FastAPI, one TutorEngine per websocket)
 ───────────────                                       ───────────────────────────────────────────────
 AudioWorklet: 16 kHz PCM, 20 ms frames ──binary WS──► LiveSTT ──► Deepgram live socket (opened at session start)
 energy VAD:                                             │           interim words → captions in the browser
   start  (80 ms voice + 300 ms pre-roll) listen_start   │
   pause  (200 ms quiet)  ───────────── listen_pause ──► Finalize → final words (~0.35 s) → SPECULATIVE turn:
   resume (talks again)   ──────────── listen_resume ──►   cancelled, nobody saw it
   end    (900 ms quiet)  ─────────────── listen_end ──►   released: held output starts flowing
                                                         │
                                                         ├─ LLM (streamed JSON) ─► FieldStream ─► SegmentPlanner
                                                         │     a correction / sentence is spoken as soon as its
                                                         │     JSON field is complete, not when the reply is done
                                                         ├─ Speaker: TTS per segment, 2 in parallel, in order
 Player: gapless Web Audio ◄─binary WS── 8-byte header ◄─┘   Aura websocket pool (en) · OpenAI TTS (hi)
 drops frames of any turn it didn't accept                every event and frame goes through engine.emit():
 client_seq filter on every JSON event                    dropped if its turn is no longer current
```

| File | Responsibility |
|---|---|
| `server.py` | HTTP + websocket (binary audio in, JSON + binary audio out), origin allowlist, serves `web/dist` |
| `tutor/engine.py` | the orchestration: listening, speculation, turns, commit points, emitting |
| `tutor/stt_live.py` | Deepgram streaming connection, Finalize bookkeeping, dropped-word repair, REST fallback |
| `tutor/jsonstream.py` | incremental parser for the LLM's streamed JSON |
| `tutor/corrections.py` | which corrections are spoken; turns the JSON stream into speakable segments |
| `tutor/speaker.py` | per-segment TTS, prefetch, ordered binary delivery |
| `tutor/turns.py` | turn ids, cancellation, held output, the stale check |
| `tutor/tts.py`, `llm.py`, `stt.py` | provider clients: pools, warm-up, timeouts, fallbacks |
| `tutor/session.py`, `prompts.py`, `schema.py`, `proficiency.py`, `summary.py`, `pronunciation.py` | learner state, prompts, JSON contract, level, report, word flags |
| `web/src/lib/client.ts` | the browser half of the protocol: socket, mic → VAD → events, playback, stale filter |
| `web/src/lib/{mic,player,bank}.ts`, `web/public/mic-worklet.js` | capture + VAD, gapless player, mistake bank |
| `web/src/components/` | setup, session (conversation, dock, side panel, latency waterfall), practice sheet, report |

---

## 3. Models and services: what and why

| Job | Choice | Why |
|---|---|---|
| Speech-to-text | **Deepgram Nova-3, `language=multi`, live websocket** | Handles Hindi↔English code-switching inside one utterance. Streaming means the audio is already transcribed while the learner talks; `Finalize` returns the last words ~0.35 s after they stop (REST took ~1.9 s from India). |
| STT fallback | Deepgram REST, then **Groq `whisper-large-v3-turbo`** | Each utterance keeps its audio, so if the socket drops mid-sentence the same audio goes over REST and the learner never notices. |
| LLM | **OpenAI `gpt-5.4-mini`**, reasoning `none`, `service_tier=priority`, streamed | Fastest first token of the models measured on the real prompt (median ~0.76 s vs 0.8–1.1 s for `gpt-4.1-mini`, `gpt-5.4-nano`, `gpt-4.1-nano`), solid Hindi/Hinglish, follows persona details (feminine Hindi forms). |
| LLM fallbacks | `gpt-4.1-mini`, then Groq `gpt-oss-120b` | On a rate limit, an outage, a bad key, no credit, or no first token within 4.5 s. |
| English voice | **Deepgram Aura-2 (`aura-2-thalia-en`) over persistent websockets** | ~0.35 s to first audio (OpenAI TTS: ~0.68 s; REST: ~1.1 s). |
| Hindi voice | **OpenAI `gpt-4o-mini-tts`** with Indian-accent instructions | Aura has no Hindi voice. Streams PCM. |
| Voice fallbacks | edge-tts (Indian English / Hindi neural voices), then the browser's `speechSynthesis` | A 60 s circuit breaker skips a provider that just failed, so every sentence doesn't pay for its timeout. |

**Why FastAPI + a custom React client instead of Streamlit/Gradio:** interruption and latency are the
core of this task. That needs a socket that streams raw audio both ways, cancels work mid-flight, and
stops playback in the browser without a round trip.

---

## 4. Design decisions

### 4.1 Latency: what happens in the ~2 s after the learner stops

Measured per turn (the side panel draws this as a waterfall):

| Step | Time after the last word | How |
|---|---|---|
| VAD says "pause" | 200 ms | browser energy VAD |
| Final words | ~540 ms | `Finalize` on the live socket (audio was already there) |
| LLM first token | ~1.3 s | request starts *at the pause*, speculatively; prompt cached; priority tier; warm connection |
| First speakable segment | +0.1 s | parsed out of the streaming JSON, not after the whole reply |
| First audio byte | +0.35 s | Aura websocket already open at the right speed |
| Learner hears Riya | **~1.8–2.0 s** | released at 900 ms of silence, so nothing is spoken over a thinking pause |

The pieces that made the difference (6.3 s → ~2 s):
- **Speculation.** At 200 ms of silence the server asks Deepgram for the final words and starts the
  whole turn (LLM, TTS) with all output *held*. If the learner keeps talking (`resume`), the turn is
  cancelled and nobody ever saw it. If they're done (`end`, 900 ms), the held events and audio are
  released at once. A long, learner-friendly end-of-turn wait therefore costs nothing. Speculation
  starts only from Deepgram's *final* words: interim results lag ~1 s and nearly always miss the
  last words.
- **Streaming JSON → speech.** The LLM still returns one JSON object (reply + analysis), but keys are
  ordered for speech and parsed incrementally (`jsonstream.py`). A spoken correction starts as soon as
  `correction.corrected` is complete; reply sentences start as they're finished; the first one may be
  as short as "Thanks.".
- **Prompt caching:** the long static system prompt comes first and the dynamic context last, with a
  stable `prompt_cache_key`.
- **Nothing on the critical path opens a connection.** Deepgram live opens at session start (1–3 s
  from India); LLM and TTS connections are warmed at boot and every 25 s.

Things found by measuring, not guessing:
- **Aura holds back the last sentence** of a text: ~560 ms to first audio for "Thanks." but ~310 ms
  for "Thanks. " with a trailing space. Same audio. One character, −250 ms on every turn.
- **Aura's speed is per socket**, and sockets were pre-warmed at 1.0 while A2 learners hear 0.9, so
  every session's first sentence paid a handshake. Warm-up now uses the learner's speed.
- **Deepgram allows 20 `Flush` per TTS socket per minute.** The 21st never gets a `Flushed`, so the
  sentence hung for 5 s. The pool is shared by all learners, so this would have hit under real load.
  Each socket now counts its flushes in a sliding window, retires itself at 18, and a spare is opened
  in the background.
- **Waiting for a Finalize by stream time** sometimes waited out the 1.5 s timeout, because Deepgram's
  answer covers 10–40 ms less than was sent. It now counts answers (exactly one per Finalize).
- **Streaming Nova-3 sometimes drops the last word** ("…the salary was very" for "…very less."), and no
  later message brings it back. On a correct transcript the last word ends 0.07–0.24 s *after* the
  voice energy does; on a dropped word, the voice runs ~0.3 s past it. When that happens, just the
  audio after the last word is resent on the live socket with silence behind it (~0.3 s), with REST
  (~2 s) as the fallback. Normal turns pay nothing.

### 4.2 Interruptions and stale responses (section E of the brief)

| Scenario | What happens |
|---|---|
| **Learner talks over Riya** (voice or tap) | The browser stops audio immediately and sends `interrupt{turn_id, played_segments}`. The server cancels the turn (LLM and TTS) and **rewrites Riya's history entry to only the segments the learner heard**, plus "[learner interrupted me here]". |
| **Learner pauses, then keeps talking** | The speculative answer for the first half is cancelled; its output was held, so nothing reached the browser. |
| **Learner changes the question while Riya is thinking** | The new utterance starts a new turn, which cancels the old one mid-LLM. The prompt tells the LLM to answer the latest message using the earlier one as context. |
| **Learner switches to Hindi/Hinglish** | Understood as usual. Riya says "In English, you can say: …" and answers the content. Logged as a Hindi switch, not a mistake. |

**Stale output is prevented in three independent layers:**
1. **Server:** every JSON event and audio frame goes through `TutorEngine.emit()`, which drops it unless
   its turn is still current. Cancelling the task also stops the network calls.
2. **Client, JSON:** every submission carries `client_seq`, echoed on every event of that turn; the
   client ignores anything that isn't for its latest submission. An interrupt bumps it too.
3. **Client, audio:** every binary frame carries its server turn id in an 8-byte header; frames are
   played only for the turn whose events were accepted.

**Consistency under cancellation:** state changes only at two commit points, never across an
`await`. The learner's message is committed when the turn is *released* (never for a speculative turn
that gets cancelled); the analysis and Riya's message are committed together when the LLM finishes. An
interrupt before that stores only the segments the learner heard.

### 4.3 Conversational memory
- A **rolling window** of the last 16 messages goes to the LLM verbatim.
- **Learner facts** (name, target job, experience, food preferences…) are extracted every turn,
  stored as key/values and injected into the prompt, so they outlive the window. The side panel shows them.
- Topic changes are recorded as notes in the history and as a list of visited topics.

### 4.4 Correcting without killing the conversation
The LLM picks **at most one** mistake per turn and rates it minor or major. `corrections.py` decides
whether it is *spoken*:
- minor → shown on screen only
- learner is confused / asking a question / changing topic → shown only
- a correction was already spoken last turn → shown only
- otherwise → spoken first: "A better way to say it: …", then a one-line Hindi explanation, then the reply

The decision is made the moment the correction's fields arrive in the stream, so a spoken correction
is the first thing the learner hears. Every correction goes into the summary; the card says whether
Riya said it or noted it quietly, and lights up while she says it.

### 4.5 Adaptive difficulty
`proficiency.py` keeps a 1–5 score (A1–C1): the LLM's per-message estimate (65%) blended with
heuristics (answer length, Hindi usage, major errors) in an exponential moving average. The level only
changes after two turns past a boundary. A change rebuilds the prompt's speaking style (vocabulary,
sentence length, question type), slows or speeds the voice, and shows "Level up: A2 → B1" in the chat.

### 4.6 Session summary
The factual parts (mistakes table, corrections with Hindi explanations, Hindi switches, level
trajectory) are rendered **from session state**, so they can't be hallucinated. The LLM writes only
the judgement: three practice items tied to the learner's actual errors, strengths, and an indicative
assessment. If that call fails, a heuristic fallback still fills every section.

### 4.7 Error handling
| Failure | Behaviour |
|---|---|
| Silence / too short | "I didn't catch that…", nothing committed |
| Deepgram live socket drops mid-utterance | That utterance's buffered audio goes to REST STT (Deepgram, then Groq Whisper); the socket reconnects in the background |
| Deepgram drops the last word | Detected from the audio, recovered (§4.1) |
| LLM: no first token in 4.5 s, 5xx, 429, bad key, no credit | Next route (main → fallback model → Groq). Priority tier refused → retried on standard. If every route fails, a friendly error; the learner's words are kept |
| LLM stream breaks after Riya started speaking | Keeps what was said |
| Invalid JSON | Falls back to a non-streamed JSON call if nothing was spoken yet; prose without JSON is used as the reply |
| TTS failure before the first byte | Next provider (Aura ws → Aura REST → OpenAI → edge), then the browser's voice for that segment |
| TTS flush limit | Avoided by the pool; an `EXCESSIVE_FLUSH` warning fails over instead of hanging |
| Missing API keys | Shown on the start screen |
| Socket closes | Running turn cancelled; the page reconnects and says so |

### 4.8 Pronunciation spotlight
Two stages: a free hint on every turn, and a careful check only when the learner practises a word.

**Spotting.** Deepgram returns a confidence score for every word. `pronunciation.py` flags at most
three low-confidence words per message (threshold 0.70, `PRON_FLAG_BELOW`), skipping Hindi words, very
short words and very common words. Low confidence can also mean noise or mumbling, so the UI only says
"Riya wasn't sure she heard this clearly".

**Practising.** Tapping a word opens a practice sheet. Riya says it slowly, and meanwhile the text LLM
looks up the word's standard IPA (~1 s). The learner says the word, and two judges hear the same
recording in parallel:
- Deepgram (live STT) must recognise the target word.
- `gpt-audio` (an OpenAI audio-input model, `PRON_MODEL`) is given the target IPA. It writes down the
  IPA of what it heard, compares sound by sound, and returns a 0-100 score, the sounds to fix and a
  tip in Hindi. Two system prompts run at once and their answers are pooled, because the model
  sometimes replies as if it got no audio.

The word passes when the score is ≥ 80 **and** Deepgram recognised it. If the audio model is
unavailable or declines to answer, the Deepgram check decides (pass at confidence ≥ 0.80), as before.
The check takes ~2.5 s, runs beside the conversation and never cancels a turn.

What the testing showed. Eight recordings (four words, each said right and wrong), two runs each,
11/16 verdicts were right:
- **Caught, with useful tips:** "wegetable" (score 50-60 vs 85 for the right one) and "comfort table"
  (70: "reduce the second syllable").
- **Missed:** "tree" for "three". It hears both recordings as "tree" (scores 75-80). It also let "vorld" pass for "world".
- **Asking it to write the target IPA itself** made it reply "please play the recording" 10 times out of
  12. That is why the IPA is looked up separately.

This is a model's judgement of the sounds, not forced-alignment phoneme scoring, and the test
recordings were synthetic, not real learners.

### 4.9 Mistake bank and warm-up (memory across sessions)
Every correction is saved in `localStorage` when it happens. On **Start**, up to two unfixed mistakes
(serious and recent first) are sent with the `start` message; the server sanitises them. Riya opens
with "Last time you said …, can you say it correctly now?", the LLM returns `review_result` in the same
JSON, and the report adds "Warm-up: x/y fixed" plus a corrections-per-session chart. No account or
database is needed; the trade-off is that the bank is per browser.

---

### 4.10 Focusing on the learner's voice
Hands-free mode has to tell the learner from everyone else in the room. The browser does it in three layers (`web/src/lib/mic.ts`):
1. **Mic processing:** echo cancellation and noise suppression, plus the browser's or OS's own `voiceIsolation` where
   it exists (it keeps the main voice and removes other sounds). Browsers without it ignore the setting.
2. **Near-field gate ("Only my voice", on by default).** The learner sits close to the mic, so their voice arrives much
   louder than someone across the room or a TV. Each time the server confirms an utterance was real speech (a
   transcript with words came back), the VAD learns the learner's typical level. From then on:
   - a voice below ~35% of that level can't start a turn or interrupt Riya;
   - while the learner talks, anything below ~30% counts as silence, so background chatter can't keep their turn
     open after they stop.

   The gate never asks for more than a fixed loudness, so a learner who once spoke loudly isn't locked out, and
   tap-to-talk always works.
3. **Echo guard:** while Riya speaks the threshold is raised, so leftover echo of her own voice doesn't count as
   the learner.

In a simulation, a voice at 25% of the learner's level started nothing, and the learner's turn ended 0.9 s after
they stopped even with chatter going on. A learner speaking at 60% of their usual level still got through.
This works on loudness, not voice identity. A second person speaking as close to the mic still gets through.

## 5. Evaluation

`python -m scripts.eval --voice` runs one continuous session against the real services through the
same streaming path as the browser. Each learner line is synthesised with a *different* voice
(OpenAI `ash`, Indian accent), resampled to 16 kHz and streamed in real time in 20 ms frames, with the
same `pause` / `resume` / `end` events the browser VAD sends. Cases:

1. Grammar: *"Yesterday I go to the office and I meet my manager for discuss my project."*
2. Word choice: *"…the salary was very less."*
3. Hinglish: *"Actually mera experience customer support mein hai, maine teen saal kaam kiya hai."*
4. Doesn't understand: *"Sorry, I did not understand. Aap kya puchh rahe ho? Samajh nahi aaya."*
5. Topic change: *"Can we stop the interview now? I want to practise ordering food at a restaurant."*
6. Correct sentence, which must **not** be corrected out loud
7. **Thinking pause mid-sentence:** *"For dessert I want something cold, … maybe a mango kulfi."* The
   speculative answer to the first half must be thrown away; exactly one answer, to the whole sentence
8. Memory: *"…do you remember what work experience I told you about?"*
9. New question 150 ms after the first: the first answer must never be delivered
10. **Barge-in:** talk over Riya's answer; nothing more of it may arrive, and her history must keep only what was heard

### Results

10 Dec 2026, `--voice`, home connection in India: **10/10 passed.**

| Latency (server side: last speech frame → first audio byte out) | |
|---|---|
| End of learner speech → first audio | **2025 ms** mean (median 1969, min 1701, max 2400) |
| Speech end → final transcript | 584 ms mean (median 541) |
| LLM time to first token | 799 ms mean (median 758) |
| TTS time to first byte | 393 ms mean (median 346) |

In a real browser (Chrome with a recorded learner clip as the microphone), the client-measured
"learner stopped → Riya's voice started" was **1.83 s** for the same grammar sentence.

How it got there:

| Version | End of speech → first audio |
|---|---|
| Record → upload → REST STT → whole JSON → TTS per sentence (edge) | 6.3 s mean (4.9–7.3) |
| Live STT, streamed LLM → segments, Aura websocket, speculation | 2.4 s mean (1.8–3.0, one 4.1 s outlier) |
| + trailing-space trick, flush-limit pool, speed-aware warm-up, Finalize ack counting | **2.0 s mean (1.7–2.4)** |

What the eval caught along the way:
- **"…the salary was very"**: streaming STT dropped "less", the exact word the vocabulary case is about.
  Found because the eval prints what was heard; fixed with the dropped-tail repair (§4.1).
- **A 5 s stall** after ~20 sentences: Deepgram's TTS flush limit (§4.1).
- **Correcting the transcript instead of the learner**: Deepgram heard "lassi" as "lassie" and the
  model "corrected" it. The prompt now says only a transcript is visible; it is at most noted quietly.
- Full report: [eval/results.md](eval/results.md)

### Limitations
- **The LLM is now the biggest step** (~0.7–1.3 s to first token, with occasional 2 s outliers). The
  next win is a smaller, faster model for the first sentence, or a realtime speech-to-speech model.
- **The VAD is energy-based.** The near-field gate (4.10) keeps quieter voices out, but loud non-speech noise
  close to the mic can still start a turn. It was tuned in simulation, not in many real rooms. Tap-to-talk is the
  reliable mode.
- **Echo:** barge-in relies on the browser's echo cancellation; with loud speakers Riya can interrupt
  herself. Headphones fix it.
- **Two voices.** English (Aura) and Hindi (OpenAI) are different voices, because Aura has no Hindi.
  Using OpenAI for both is one setting (`TTS_ENGLISH_PROVIDER=openai`) at ~0.3 s more per turn.
- **The level estimate is indicative**, from a handful of short turns.
- **STT "corrects" learners:** smart formatting sometimes fixes small grammar slips before the LLM sees them.
- **Pronunciation feedback is an AI judgement, not measurement.** Spotting uses STT confidence; the
  practice check is an audio model's opinion (11/16 right in testing, weak on th→t). See 4.8.
- **State is in memory, per websocket.** Reloading loses the current session (the mistake bank survives).
- **Render's free plan sleeps** after 15 idle minutes; the first visit after that waits ~1 min.

### What I'd improve next
1. A neural VAD (Silero via ONNX in the AudioWorklet) for robust hands-free mode in noisy rooms.
2. Try a realtime speech-to-speech model for the conversational reply, keeping this pipeline for analysis.
3. Server-side mistake bank (SQLite + learner id) with spaced repetition.
4. Forced-alignment phoneme scoring (e.g. a wav2vec2 phoneme model) to replace the audio model's judgement.
5. A labelled set of 50+ learner utterances to measure correction precision/recall.
