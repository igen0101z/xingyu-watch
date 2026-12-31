"""Standalone OpenAI-compatible CPU voice service (`voice-cpu`).

Exposes standard OpenAI endpoints so WatchBot Gateway connects via its existing
`openai_audio` voice provider without adding a new provider type:
- `GET  /health`
- `GET  /v1/models`
- `GET  /v1/voices` (alias: `GET /v1/audio/voices`)
- `POST /v1/audio/speech`
- `POST /v1/audio/transcriptions`
"""

from __future__ import annotations

import asyncio
import hmac
import logging
from typing import Any

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Response, UploadFile
from pydantic import BaseModel, Field

from . import __version__
from .config import VoiceCpuSettings
from .engines import (
    ComponentUnavailableError,
    InvalidVoiceError,
    OnnxVoiceBackend,
    VoiceEngineBackend,
)

logger = logging.getLogger("watchbot.voice_cpu")


MAX_AUDIO_BYTES = 25 * 1024 * 1024  # both limits are the ones of the OpenAI interface


class SpeechRequest(BaseModel):
    model: str = "tts-1"
    input: str = Field(max_length=4096)
    voice: str = ""
    response_format: str = "wav"
    speed: float = Field(default=1.0, ge=0.5, le=2.0)
    language: str = ""


def create_app(
    *,
    settings: VoiceCpuSettings | None = None,
    backend: VoiceEngineBackend | None = None,
) -> FastAPI:
    cfg = settings or VoiceCpuSettings.from_env()
    eng: VoiceEngineBackend = backend or OnnxVoiceBackend(cfg)

    app = FastAPI(title="WatchBot CPU Voice Service", version=__version__)
    app.state.settings = cfg
    app.state.backend = eng

    def _require_auth(authorization: str | None = Header(default=None)) -> None:
        expected = cfg.api_key
        if not expected:
            return
        token = ""
        if authorization and authorization.lower().startswith("bearer "):
            token = authorization[7:].strip()
        if not token or not hmac.compare_digest(token, expected):
            raise HTTPException(status_code=401, detail="Invalid or missing Bearer token")

    @app.get("/health")
    async def health() -> dict[str, Any]:
        info = eng.health_info()
        info["version"] = __version__
        return info

    @app.get("/v1/models", dependencies=[Depends(_require_auth)])
    async def list_models() -> dict[str, Any]:
        return {"object": "list", "data": eng.list_models()}

    @app.get("/v1/voices", dependencies=[Depends(_require_auth)])
    @app.get("/v1/audio/voices", dependencies=[Depends(_require_auth)])
    async def list_voices() -> dict[str, Any]:
        return eng.list_voices()

    @app.post("/v1/audio/speech", dependencies=[Depends(_require_auth)])
    async def create_speech(req: SpeechRequest, x_voice_language: str = Header(default="")) -> Response:
        try:
            res = await asyncio.to_thread(
                eng.synthesize,
                req.input,
                voice=req.voice,
                speed=req.speed,
                response_format=req.response_format,
                language_hint=req.language or x_voice_language,
            )
        except ComponentUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc), headers={"X-Voice-Missing": exc.part})
        except (InvalidVoiceError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            logger.exception("TTS synthesis failed")
            raise HTTPException(status_code=500, detail=f"語音合成失敗：{exc}")
        return Response(
            content=res.audio_bytes,
            media_type=res.media_type,
            headers={
                "X-Voice-Id": res.voice,
                "X-Voice-Model": res.model,
                "X-Voice-Language": res.language,
            },
        )

    @app.post("/v1/audio/transcriptions", dependencies=[Depends(_require_auth)])
    async def create_transcription(
        file: UploadFile = File(...),
        model: str = Form(default="sensevoice-small-int8"),
        language: str = Form(default=""),
        response_format: str = Form(default="json"),
    ) -> Any:
        if (file.size or 0) > MAX_AUDIO_BYTES:
            raise HTTPException(status_code=413, detail="音檔太大（上限 25 MB）")
        raw = await file.read()
        if not raw:
            raise HTTPException(status_code=400, detail="上傳音檔為空")
        try:
            res = await asyncio.to_thread(
                eng.transcribe,
                raw,
                filename=file.filename or "audio.wav",
                language=language,
            )
        except ComponentUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc), headers={"X-Voice-Missing": exc.part})
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except Exception as exc:
            logger.exception("ASR transcription failed")
            raise HTTPException(status_code=500, detail=f"語音辨識失敗：{exc}")

        fmt = (response_format or "json").strip().lower()
        if fmt == "text":
            return Response(content=res.text, media_type="text/plain; charset=utf-8")
        if fmt == "verbose_json":
            return {
                "task": "transcribe",
                "language": res.language,
                "duration": res.duration_sec,
                "text": res.text,
            }
        return {"text": res.text}

    return app


app = create_app()
