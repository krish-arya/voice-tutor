"""FastAPI entrypoint: serves the web client and one websocket per learner session."""
import asyncio
import base64
import binascii
import json
import logging
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from tutor.config import settings
from tutor.engine import TutorEngine
from tutor.llm import LLMClient
from tutor.prompts import LEVEL_NAMES, TOPICS
from tutor.stt import SpeechToText
from tutor.tts import TextToSpeech

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("server")

STATIC = Path(__file__).parent / "static"

MAX_AUDIO_BYTES = 6 * 1024 * 1024  # ~ several minutes of opus, way more than one utterance

app = FastAPI(title="Voice English Tutor")

# shared, stateless clients (connection pools); all per-learner state lives in TutorEngine
llm = LLMClient(settings)
stt = SpeechToText(settings)
tts = TextToSpeech(settings)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html")


@app.get("/health")
async def health():
    return {
        "deepgram": bool(settings.deepgram_api_key),
        "groq": bool(settings.groq_api_key),
        "llm_model": settings.llm_model,
    }


@app.get("/config")
async def client_config():
    return {
        "topics": [{"id": k, "label": v["label"]} for k, v in TOPICS.items()],
        "levels": [{"id": k, "label": v} for k, v in LEVEL_NAMES.items()],
        "stt_ready": stt.available,
        "llm_ready": bool(settings.llm_api_key),
    }


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    send_lock = asyncio.Lock()

    async def send(payload: dict) -> None:
        async with send_lock:  # turn tasks and the receive loop both send
            try:
                await ws.send_text(json.dumps(payload, ensure_ascii=False))
            except (WebSocketDisconnect, RuntimeError):
                log.info("socket closed, dropping %s", payload.get("type"))

    engine = TutorEngine(send, llm, stt, tts, settings)
    try:
        while True:
            raw = await ws.receive_text()
            try:
                await handle(engine, json.loads(raw))
            except (ValueError, KeyError, binascii.Error) as e:
                await send({"type": "error", "where": "client", "message": f"bad message: {e}"})
            except RuntimeError as e:  # e.g. audio before start
                await send({"type": "error", "where": "client", "message": str(e)})
    except WebSocketDisconnect:
        log.info("client disconnected")
    finally:
        engine.turns.cancel()


async def handle(engine: TutorEngine, msg: dict) -> None:
    kind = msg.get("type")
    seq = msg.get("client_seq")
    seq = int(seq) if seq is not None else None
    if kind == "start":
        level = msg.get("level")
        await engine.start(msg.get("topic", "everyday"), int(level) if level not in (None, "", "auto") else None, seq)
    elif kind == "audio":
        audio = base64.b64decode(msg.get("data") or "")
        if len(audio) > MAX_AUDIO_BYTES:
            raise ValueError("recording too long")
        engine.submit_audio(audio, msg.get("mime"), msg.get("duration_ms"), seq)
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
        await engine.emit(None, {"type": "pong"})
    else:
        raise ValueError(f"unknown type {kind!r}")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("server:app", host="127.0.0.1", port=8000, reload=False)
