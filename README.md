# Riya: a voice English tutor for Hindi speakers

You talk to Riya in English, Hindi or Hinglish, and she holds a role-play conversation with you. There are 10 situations,
such as a job interview, a restaurant, a doctor's visit or a bank. She corrects the mistakes that matter, explains them
in one line of Hindi, and switches to Hindi when you're stuck. She also adapts to your level and writes a summary at the
end. Riya starts speaking **about 2 s after you stop**.

Live: https://voice-tutor-three.vercel.app (backend on Render's free plan: the first visit after it sleeps takes ~1 min)

## Architecture

```mermaid
flowchart LR
  subgraph Browser["Browser · React"]
    MIC["Mic · AudioWorklet<br/>16 kHz PCM, 20 ms frames"]
    VAD["Voice activity detector<br/>pause 200 ms · end 900 ms<br/>'only my voice' gate"]
    PLAY["Web Audio player<br/>plays only the current turn"]
  end

  subgraph Server["Server · FastAPI · one TutorEngine per WebSocket"]
    STT["Live STT<br/>Deepgram Nova-3 multilingual"]
    TURNS["Turn manager<br/>turn ids · cancel · held output"]
    LLM["gpt-5.4-mini · streamed JSON<br/>hindi_help → correction → reply<br/>+ analysis: intent, facts, level"]
    PLAN["Segment planner<br/>speaks each sentence as soon<br/>as its JSON field is complete"]
    TTS["Speaker · TTS per sentence<br/>Aura-2 for English · gpt-4o-mini-tts for Hindi"]
    GATE{"emit gate:<br/>is this turn current?"}
    STATE[("Session state<br/>history · facts · level · mistakes")]
  end

  MIC -- "audio frames" --> STT
  VAD -- "pause / resume / end" --> TURNS
  STT -- "final words" --> TURNS
  TURNS -- "start at pause, output held<br/>release at end · cancel on resume" --> LLM
  STATE -. "context" .-> LLM
  LLM --> PLAN --> TTS --> GATE
  GATE -- "audio + events" --> PLAY
  GATE -. "stale" .-> DROP(["dropped"])
  LLM -- "commit when done" --> STATE
```

**One turn:**
1. Audio streams to Deepgram while you talk.
2. At a 200 ms pause the server gets the final words and starts the LLM and TTS straight away, but holds all output back.
   If you keep talking, that answer is thrown away. When you're really done (900 ms of quiet), it's released.
3. The LLM writes one JSON object, with its keys in the order Riya speaks them. Each sentence goes to TTS as soon as it's
   complete, while the model is still writing the next one.

## Models and why

| Job | Model / service | Why |
|---|---|---|
| Speech-to-text | **Deepgram Nova-3** (`language=multi`, live WebSocket) | Handles Hindi↔English switching inside one sentence. It transcribes while you talk, so the final words arrive ~0.4 s after you stop (uploading the recording took ~1.9 s). |
| Conversation and analysis | **OpenAI `gpt-5.4-mini`** (reasoning off, priority tier, streamed) | Fastest first token on the real prompt (~0.76 s median), good Hindi/Hinglish, keeps the persona. Falls back to `gpt-4.1-mini`, then Groq `gpt-oss-120b`. |
| English voice | **Deepgram Aura-2** over kept-open WebSockets | ~0.35 s to first audio, vs ~0.7 s for OpenAI TTS. |
| Hindi voice | **OpenAI `gpt-4o-mini-tts`** | Aura has no Hindi voice. |
| Pronunciation check | **OpenAI `gpt-audio`** | Listens to a practised word and names the sound that was off. `gpt-audio-mini` couldn't tell right from wrong in testing. |
| Fallbacks | Deepgram REST → Groq Whisper (STT); edge-tts → browser voice (TTS) | A provider failure costs one sentence, not the session. |

## Beyond the brief

- Hands-free talking, with an "only my voice" filter.
- Pronunciation practice on the words speech recognition was unsure of.
- A mistake bank in your browser: the next session opens with a warm-up on your old mistakes, and Riya judges
  each one fixed or not yet.
- Answer hints in Hindi.
- Automatic level finding over your first 3 answers.
- Guards against blaming you for speech-recognition errors.
- A latency breakdown for each turn and a progress chart in the report.
- Deployed online, with a backup for every service.
- 10 evaluation cases spoken in a real voice instead of 5 scripted utterances.

## Key decisions

- **FastAPI + React instead of Streamlit/Gradio.** Interruptions and latency need raw audio streaming both ways over one
  WebSocket, work that can be cancelled mid-flight, and playback that stops instantly in the browser.
- **One LLM call per turn.** The reply and the analysis (correction, language, intent, facts, level estimate) come back
  together, which saves a round trip per turn.
- **Speculation.** The answer starts at the first pause and is released at the end of the turn. So a patient 900 ms
  wait before deciding you've finished costs no time.
- **Quick acknowledgements.** If Riya's reply hasn't started 350 ms after you finish, she says "Okay.",
  "Mm-hmm.", "I see." or "Got it." in her own voice, never the same one twice in a row, and the reply follows
  straight after. The clips are made once per session and played by the browser, so they never enter her
  history, and the latency numbers still measure the real reply. When the answer was already prepared at your
  pause, it plays first and no filler is needed.
- **Old replies are never played.** This is handled in three places:
  - **Server:** every event and audio frame passes a gate that checks its turn id. Cancelling a turn also cancels its
    LLM and TTS calls.
  - **Browser events:** every request carries a sequence number, and the browser ignores events from older requests.
  - **Browser audio:** every audio frame carries its turn id, and only the accepted turn plays.
- **State changes in two commit steps,** with no waiting in between. Your message is saved when the turn is released;
  Riya's message and the analysis are saved when the LLM finishes. If you interrupt, Riya's history keeps only the
  sentences you actually heard.
- **Corrections don't interrupt the conversation.**
  - The LLM picks at most one mistake per message and rates it major or minor.
  - Only major mistakes are spoken, and never two turns in a row, or while you're confused or asking something.
  - The rest go on screen and into the summary.
- **Speech-recognition errors are not counted as your mistakes.**
  - Deepgram gets a list of words to expect for each topic, such as "waiter", which can be heard as "baiter"
    because the Hindi व sits between w and v.
  - Words Deepgram was unsure of (confidence under 0.70) reach the LLM marked `(?)`. It is told to work out the
    meant word from context and never correct it.
  - The model sometimes breaks that rule, so the code also drops any correction that only replaces unsure
    words. A correction that differs from the original only in case or punctuation is dropped too.
- **Interruptions.** All three cases in the brief are handled:
  - **Talking over Riya:** her audio stops in the browser at once. The server cancels the turn, including its LLM
    and TTS calls, and keeps in her history only the sentences you heard.
  - **Changing your question while Riya is preparing an answer:** if you speak again before the answer is
    released, it is thrown away. If you speak while she's still thinking, your new words join the same message
    and one answer covers both.
  - **Hindi or Hinglish mid-conversation:** Riya answers what you meant and tells you how to say it in English.
    That turn gets no grammar correction.
- **Pronunciation practice.**
  - Each turn, up to 3 words Deepgram was unsure of are underlined in your transcript. Short and very common
    words are skipped, because they are often unclear for reasons that aren't pronunciation.
  - Tap one: Riya says it slowly, then you say it. `gpt-audio` and Deepgram check the same recording at once.
  - The word passes only if `gpt-audio` scores it 80 or more and Deepgram recognises it with confidence of
    0.80 or more. You see the score, which sound was off and a tip in Hindi.
  - `gpt-audio` is given the word's standard pronunciation in phonetic spelling (IPA). Without it, the model
    mostly replied "please play the recording". It is also asked with two prompts at once, and the answers are
    combined, because with one prompt it sometimes acted as if there were no audio.
- **Answer hints.** When Riya asks a question, you can tap for a hint: what she's asking, in Hindi, and the first
  few words of a possible answer.
- **Memory has two layers.** The last 16 messages go to the LLM word for word. Facts about you (name, target job…) are
  extracted every turn and included every time, so they survive after those messages drop out.
- **Adaptive level.**
  - The LLM's estimate is blended with simple signals: answer length, Hindi use, major mistakes.
  - The level only changes after two turns past a boundary, so it doesn't flip back and forth.
  - It sets vocabulary, sentence length, question style and voice speed.
  - "Let Riya figure it out" finds your level over the first 3 answers.
- **The summary's facts come from saved session data,** so they can't be made up. The LLM writes only the three practice
  items and the assessment, and there's a rule-based fallback if it fails.
- **"Only my voice."** The browser's voice isolation is used where available. The voice detector also learns how loud
  you are from confirmed turns, so quieter voices in the room (other people, a TV) can't start a turn, interrupt Riya,
  or keep your turn open.
- **No database.** There are no accounts. Session state lives as long as its WebSocket, and the mistake bank
  (warm-up retries in the next session) is kept in your browser.
- **Deployment.** The UI is on Vercel. The backend runs in Docker on Render, because Vercel functions can't hold a
  long-lived WebSocket. Only the UI's site (`ALLOWED_ORIGINS`) can open a session.

## Evaluation

`python -m scripts.eval --voice` streams 10 scripted learner utterances through the same path the browser uses. Each
utterance is a synthesised Indian-accent voice, sent in real time. The cases:
1. a grammar mistake;
2. a word-choice mistake;
3. Hinglish;
4. "samajh nahi aaya";
5. a topic change;
6. a correct sentence (must not be corrected aloud);
7. a thinking pause mid-sentence;
8. a memory question;
9. a changed question;
10. talking over Riya (barge-in).

**10/10 passed** (10 Dec 2026, from India). Time from the end of the learner's speech to Riya's first audio:
**2.0 s mean** (1.7–2.4 s), down from 6.3 s in the first version. In Chrome it measured 1.83 s. Every reply is in
[eval/results.md](eval/results.md).

**Incorrect or unexpected responses found along the way:**
- **"…the salary was very":** streaming STT dropped "less", the very word the vocabulary case tests. Fixed: the
  server spots a dropped last word from the audio and re-sends that bit.
- **"lassi" heard as "lassie":** the model then "corrected" the learner for the transcription error. Fixed in the
  prompt: never correct spelling or STT glitches.
- **A 5 s silence mid-reply after ~20 sentences:** Deepgram's TTS allows 20 flushes per socket per minute. The
  socket pool now counts them and rotates sockets before the limit.
- **Small slips silently fixed by STT formatting** before the LLM sees them, so some mistakes are never corrected.
  Still open.

**Limitations:**
- The LLM is the slowest step (~0.8 s to its first word).
- The voice detector works on loudness: a loud noise close to the mic can still start a turn.
- Pronunciation feedback is an AI's judgement, not phoneme measurement: 11 of 16 verdicts right in testing, weak on
  th→t.
- Without headphones, Riya can hear her own voice and stop herself.

**Next:**
- a neural voice detector;
- forced-alignment phoneme scoring;
- a server-side mistake bank with spaced repetition;
- a larger labelled test set for correction accuracy.

## Setup

```bash
cp .env.example .env          # DEEPGRAM_API_KEY, OPENAI_API_KEY, GROQ_API_KEY
docker compose up --build     # http://localhost:8000
```

Without Docker (Python 3.11+, Node 20+):

```bash
pip install -r requirements.txt
cd web && npm install && npm run build && cd ..
python server.py
```

To deploy:
1. Create the backend from [`render.yaml`](render.yaml) on Render.
2. Deploy `web/` on Vercel with `VITE_BACKEND_URL` set to the Render URL.
3. Set `ALLOWED_ORIGINS` on Render to the Vercel URL.

Built with the help of Claude Code (AI coding assistant).
