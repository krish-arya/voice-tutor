"""FastAPI entrypoint: serves the web client and one websocket per learner session."""
import asyncio
import json
import logging
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from tutor.config import settings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("server")

STATIC = Path(__file__).parent / "static"

app = FastAPI(title="Voice English Tutor")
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


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    try:
        while True:
            msg = json.loads(await ws.receive_text())
            await ws.send_text(json.dumps({"type": "echo", "msg": msg.get("type")}))
    except WebSocketDisconnect:
        log.info("client disconnected")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("server:app", host="127.0.0.1", port=8000, reload=False)
