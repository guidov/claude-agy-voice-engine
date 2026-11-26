"""
Claude STT/TTS Bridge for VoiceMode and Jeannie.

Provides OpenAI-compatible endpoints:
  - STT: /v1/audio/transcriptions (forwards to whisper.cpp on Intel Arc GPU/XPU :8910)
  - TTS: /v1/audio/speech (forwards to the BlueTTS server on CPU :8885)
  - Health checks: /health, /v1/health

Listens on:
  - Port 2022 (default VoiceMode Whisper STT port)
  - Port 8880 (default VoiceMode TTS port)
Both ports serve both STT and TTS for maximum compatibility.
"""

import asyncio
import logging
import os
from typing import AsyncGenerator, Optional

import httpx
import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from pydantic import BaseModel

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("claude-voice-bridge")

WHISPER_URL = os.environ.get("WHISPER_URL", "http://127.0.0.1:8910/inference")
BLUETTS_URL = os.environ.get("BLUETTS_URL", "http://127.0.0.1:8885")
DEFAULT_TTS_SPEED = float(os.environ.get("VOICEMODE_TTS_SPEED", "1.2"))
app = FastAPI(title="Claude Voice Bridge (Whisper XPU + BlueTTS)")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


async def _backend_ok(url: str) -> bool:
    try:
        async with httpx.AsyncClient(timeout=2.0) as client:
            return (await client.get(url)).status_code == 200
    except httpx.HTTPError:
        return False


@app.get("/health")
@app.get("/v1/health")
async def health():
    """Health check endpoint expected by VoiceMode."""
    whisper_ok, bluetts_ok = await asyncio.gather(
        _backend_ok("http://127.0.0.1:8910/"), _backend_ok(f"{BLUETTS_URL}/health")
    )
    return {
        "status": "ok",
        "whisper_xpu_available": whisper_ok,
        "whisper_backend_url": WHISPER_URL,
        "bluetts_available": bluetts_ok,
        "bluetts_backend_url": BLUETTS_URL,
    }


@app.get("/v1/models")
async def list_models():
    """OpenAI-compatible models list."""
    return {
        "object": "list",
        "data": [
            {"id": "whisper-1", "object": "model", "owned_by": "openai"},
            {"id": "bluev3", "object": "model", "owned_by": "bluetts"},
        ],
    }


@app.get("/v1/audio/voices")
async def list_voices():
    """Voices and OpenAI aliases, as reported by BlueTTS."""
    async with httpx.AsyncClient(timeout=5.0) as client:
        resp = await client.get(f"{BLUETTS_URL}/v1/audio/voices")
    return JSONResponse(resp.json(), status_code=resp.status_code)


# ---------------------------------------------------------------------------
# STT (Speech-to-Text) Forwarding to whisper-server on Intel Arc GPU
# ---------------------------------------------------------------------------
@app.post("/v1/audio/transcriptions")
@app.post("/audio/transcriptions")
async def transcribe(
    file: UploadFile = File(...),
    model: Optional[str] = Form(None),
    language: Optional[str] = Form(None),
    response_format: Optional[str] = Form("json"),
    temperature: Optional[float] = Form(None),
    prompt: Optional[str] = Form(None),
):
    """
    OpenAI-compatible STT endpoint.
    Forwards incoming audio file to local whisper.cpp server running on Intel Arc GPU.
    """
    audio_bytes = await file.read()
    if not audio_bytes:
        raise HTTPException(status_code=400, detail="Empty audio file provided.")

    data = {"response_format": "json"}
    if language and language != "auto":
        data["language"] = language
    if temperature is not None:
        data["temperature"] = str(temperature)

    files = {"file": (file.filename or "chunk.wav", audio_bytes, file.content_type or "audio/wav")}

    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            resp = await client.post(WHISPER_URL, files=files, data=data)
            if resp.status_code != 200:
                logger.error(f"Whisper server error ({resp.status_code}): {resp.text}")
                raise HTTPException(status_code=resp.status_code, detail=f"Whisper backend error: {resp.text}")

            result = resp.json()
            text = result.get("text", "").strip()
            logger.info(f"Transcribed ({len(audio_bytes)} bytes): {text[:80]}...")

            if response_format == "text":
                return PlainTextResponse(text)
            elif response_format == "verbose_json":
                return JSONResponse(result)
            else:
                return JSONResponse({"text": text})

    except httpx.ConnectError:
        logger.error(f"Cannot connect to Whisper server at {WHISPER_URL}. Is whisper-server.service running?")
        raise HTTPException(
            status_code=503,
            detail=f"Whisper server at {WHISPER_URL} is offline. Please ensure whisper-server.service is running.",
        )
    except Exception as e:
        logger.error(f"Error during transcription: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ---------------------------------------------------------------------------
# TTS (Text-to-Speech) Forwarding to the BlueTTS server on CPU
# ---------------------------------------------------------------------------
class SpeechRequest(BaseModel):
    model: Optional[str] = None
    input: str
    voice: Optional[str] = None  # None -> BlueTTS's --default-voice
    response_format: Optional[str] = "pcm"
    speed: Optional[float] = None
    language: Optional[str] = None


@app.post("/v1/audio/speech")
@app.post("/audio/speech")
async def speech(req: SpeechRequest):
    """
    OpenAI-compatible TTS endpoint.
    pcm (24 kHz s16le, what VoiceMode plays) is streamed sentence by sentence so playback
    starts after the first one. Other formats come back whole, so a wav keeps real sizes in
    its header for players reading it from a file. BlueTTS errors are passed through as-is.
    """
    fmt = (req.response_format or "pcm").lower()
    payload = {
        "input": req.input,
        "response_format": fmt,
        "speed": req.speed if req.speed is not None else DEFAULT_TTS_SPEED,
    }
    if req.voice:
        payload["voice"] = req.voice
    if req.language:
        payload["language"] = req.language
    if fmt == "pcm":
        payload["stream_format"] = "audio"

    logger.info(f"TTS requested: voice={req.voice}, speed={payload['speed']}, fmt={fmt}, text='{req.input[:60]}...'")

    client = httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=2.0))
    try:
        upstream = await client.send(client.build_request("POST", f"{BLUETTS_URL}/v1/audio/speech", json=payload), stream=True)
    except httpx.ConnectError:
        await client.aclose()
        raise HTTPException(
            status_code=503,
            detail=f"BlueTTS server at {BLUETTS_URL} is offline. Please ensure bluetts.service is running.",
        )

    if upstream.status_code != 200:
        body = await upstream.aread()
        await upstream.aclose()
        await client.aclose()
        logger.error(f"BlueTTS error ({upstream.status_code}): {body[:300]!r}")
        return Response(content=body, status_code=upstream.status_code, media_type=upstream.headers.get("content-type"))

    async def relay() -> AsyncGenerator[bytes, None]:
        try:
            async for chunk in upstream.aiter_raw():
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    headers = {k: v for k, v in upstream.headers.items() if k.lower() == "x-sample-rate"}
    return StreamingResponse(relay(), media_type=upstream.headers["content-type"], headers=headers)


# ---------------------------------------------------------------------------
# Runner listening on both ports 2022 and 8880
# ---------------------------------------------------------------------------
async def run_servers():
    config_2022 = uvicorn.Config(app, host="127.0.0.1", port=2022, log_level="warning")
    config_8880 = uvicorn.Config(app, host="127.0.0.1", port=8880, log_level="warning")
    server_2022 = uvicorn.Server(config_2022)
    server_8880 = uvicorn.Server(config_8880)

    logger.info("Serving on http://127.0.0.1:2022 (Whisper STT port) and http://127.0.0.1:8880 (TTS port)")
    await asyncio.gather(server_2022.serve(), server_8880.serve())


if __name__ == "__main__":
    asyncio.run(run_servers())
