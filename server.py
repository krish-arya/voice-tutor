"""FastAPI entrypoint: serves the web client and one websocket per learner session.

Websocket protocol (see README section 3):
  client -> server  JSON: start, listen_start / listen_pause / listen_resume / listen_end, text,
                          interrupt, change_topic, end, say_word, ping
                    binary: microphone audio, 16 kHz mono s16le, 20 ms frames (between listen_start and listen_end)
  server -> client  JSON: events (transcript, caption, segment, tutor, correction, metrics, ...)
                    binary: tutor audio, 8-byte header + PCM s16le 24 kHz (or a whole mp3), see tutor/speaker.py
"""
import asyncio
import json
import logging
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from tutor.config import settings
from tutor.engine import TutorEngine
from tutor.llm import LLMClient
from tutor.pronunciation import PronJudge
from tutor.prompts import LEVEL_NAMES, TOPICS
from tutor.stt import SpeechToText
from tutor.tts import TextToSpeech, speed_for_level

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
for _name in ("httpx", "httpx2"):  # one INFO line per API request otherwise
    logging.getLogger(_name).setLevel(logging.WARNING)
log = logging.getLogger("server")

WEB = Path(__file__).parent / "web" / "dist"
MAX_FRAME_BYTES = 64 * 1024          # one mic frame is 640 bytes; anything this big is not a frame
WORD_RE = re.compile(r"^[A-Za-z][A-Za-z'-]{0,39}$")
# When the UI is hosted elsewhere (e.g. Vercel), list its origin(s) here, comma-separated; "*" works
# inside a host name for preview deploys (https://voice-tutor-*.vercel.app). Every websocket session
# spends API credit, so other sites must not be able to open one. Empty = same-origin only.
ALLOWED_ORIGINS = [o.strip().rstrip("/") for o in os.getenv("ALLOWED_ORIGINS", "").split(",") if o.strip()]
ORIGIN_RE = re.compile("^(?:" + "|".join(re.escape(o).replace(r"\*", "[a-z0-9-]*") for o in ALLOWED_ORIGINS) + ")$")     if ALLOWED_ORIGINS else None

# shared, stateless clients (connection pools); all per-learner state lives in TutorEngine
llm = LLMClient(settings)
stt = SpeechToText(settings)
tts = TextToSpeech(settings)
judge = PronJudge(settings)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # open the TLS connections before the first learner arrives (~0.5-1 s each from India)
    async def warm():
        # sessions start at level 2 unless the learner picks one, so warm that voice speed
        await asyncio.gather(llm.warm(), tts.warm(speed_for_level(2)), return_exceptions=True)

    task = asyncio.create_task(warm())
    yield
    task.cancel()


app = FastAPI(title="Riya · voice English tutor", lifespan=lifespan)
if ALLOWED_ORIGINS:
    app.add_middleware(CORSMiddleware, allow_origin_regex=ORIGIN_RE.pattern, allow_methods=["GET"], allow_headers=["*"])


def _origin_ok(ws: WebSocket) -> bool:
    origin = (ws.headers.get("origin") or "").rstrip("/")
    if not origin:
        return True  # not a browser (scripts, health checks)
    host = ws.headers.get("host", "")
    return origin.split("://", 1)[-1] == host or bool(ORIGIN_RE and ORIGIN_RE.match(origin))


@app.get("/health")
async def health():
    return {
        "deepgram": bool(settings.deepgram_api_key),
        "openai": bool(settings.openai_api_key),
        "groq": bool(settings.groq_api_key),
        "llm_provider": settings.llm_provider,
        "llm_model": settings.llm_model,
        "tts_english": settings.tts_english_provider,
        "tts_hindi": settings.tts_hindi_provider,
        "web_built": (WEB / "index.html").exists(),
    }


@app.get("/config")
async def client_config():
    return {
        "topics": [{"id": k, "label": v["label"]} for k, v in TOPICS.items()],
        "levels": [{"id": k, "label": v} for k, v in LEVEL_NAMES.items()],
        "stt_ready": stt.available,
        "streaming_stt": bool(settings.deepgram_api_key),
        "llm_ready": llm.ready,
        "llm_model": settings.llm_model,
    }


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    if not _origin_ok(ws):
        log.warning("websocket from %r refused (set ALLOWED_ORIGINS to allow it)", ws.headers.get("origin"))
        await ws.close(code=1008)
        return
    await ws.accept()
    send_lock = asyncio.Lock()
    alive = True

    async def send(payload: dict) -> None:
        nonlocal alive
        if not alive:
            return
        async with send_lock:  # turn tasks, side tasks and the receive loop all send
            try:
                await ws.send_text(json.dumps(payload, ensure_ascii=False))
            except (WebSocketDisconnect, RuntimeError):
                alive = False

    async def send_bytes(data: bytes) -> None:
        nonlocal alive
        if not alive:
            return
        async with send_lock:
            try:
                await ws.send_bytes(data)
            except (WebSocketDisconnect, RuntimeError):
                alive = False

    engine = TutorEngine(send, llm, stt, tts, settings, send_bytes=send_bytes, judge=judge)
    try:
        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                break
            if msg.get("bytes") is not None:
                if len(msg["bytes"]) <= MAX_FRAME_BYTES:
                    await engine.feed_audio(msg["bytes"])
                continue
            try:
                await handle(engine, json.loads(msg.get("text") or "{}"))
            except (ValueError, KeyError, TypeError) as e:
                await send({"type": "error", "where": "client", "message": f"bad message: {e}"})
            except RuntimeError as e:  # e.g. audio before start
                await send({"type": "error", "where": "client", "message": str(e)})
    except WebSocketDisconnect:
        pass
    finally:
        alive = False
        log.info("client disconnected")
        engine.close()


async def handle(engine: TutorEngine, msg: dict) -> None:
    kind = msg.get("type")
    seq = msg.get("client_seq")
    seq = int(seq) if seq is not None else None
    if kind == "start":
        level = msg.get("level")
        await engine.start(msg.get("topic", "everyday"), int(level) if level not in (None, "", "auto") else None, seq,
                           review=msg.get("review"))
    elif kind == "listen_start":
        mode = "word" if msg.get("mode") == "word" else "turn"
        engine.listen_start(seq, mode, _word(msg) if mode == "word" else None)
    elif kind == "listen_pause":
        await engine.listen_pause(int(msg.get("silence_ms") or 0))
    elif kind == "listen_resume":
        engine.listen_resume()
    elif kind == "listen_end":
        await engine.listen_end(int(msg.get("silence_ms") or 0))
    elif kind == "say_word":
        engine.say_word(_word(msg))
    elif kind == "text":
        engine.submit_text(str(msg.get("text", "")), seq)
    elif kind == "interrupt":
        await engine.interrupt(msg.get("turn_id"), int(msg.get("played_segments") or 0))
    elif kind == "change_topic":
        topic = msg.get("topic")
        if topic not in TOPICS:
            raise ValueError("unknown topic")
        engine.change_topic(topic, seq)
    elif kind == "end":
        engine.end(seq)
    elif kind == "ping":
        await engine.emit(None, {"type": "pong", "t": msg.get("t")})
    else:
        raise ValueError(f"unknown type {kind!r}")


def _word(msg: dict) -> str:
    word = str(msg.get("word") or "").strip()
    if not WORD_RE.match(word):
        raise ValueError("not a single English word")
    return word


if WEB.exists():
    app.mount("/", StaticFiles(directory=WEB, html=True), name="web")
else:
    @app.get("/")
    async def not_built():
        return HTMLResponse("<h2>Web client not built</h2><p>Run <code>cd web && npm install && npm run build</code>, "
                            "then reload.</p>", status_code=503)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("server:app", host=os.getenv("HOST", "127.0.0.1"), port=int(os.getenv("PORT", "8000")),
                proxy_headers=True, forwarded_allow_ips="*", reload=False)
