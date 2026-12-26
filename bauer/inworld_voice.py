"""Voz da Inworld: fala (TTS) e transcrição (STT), como no Bauer Voice.

O texto e o áudio saem desta máquina para ``api.inworld.ai``; por isso ela só é
usada quando escolhida (``BAUER_TTS_PROVIDER=inworld`` / ``STT_PROVIDER=inworld``),
nunca pela cadeia ``auto``. Usa os mesmos nomes de variável do Bauer Voice:

  INWORLD_API_KEY       credencial Base64 do portal da Inworld (obrigatória)
  INWORLD_TTS_VOICE     padrão Heitor (pt-BR)
  INWORLD_TTS_MODEL     padrão inworld-tts-2
  INWORLD_TTS_LANGUAGE  padrão pt-BR
  INWORLD_STT_MODEL     padrão inworld/inworld-stt-1
"""
from __future__ import annotations

import base64
import io
import os
import re
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .http_shared import shared_ssl_context

TTS_URL = "https://api.inworld.ai/tts/v1/voice"
STT_URL = "https://api.inworld.ai/stt/v1/transcribe"
SAMPLE_RATE = 24000
CHUNK_CHARS = 300    # pedidos curtos voltam antes
MAX_PARALLEL = 3     # mais que isso levou a 429 no Bauer Voice
RETRY_DELAYS = (1.0, 2.0, 4.0)
MAX_RETRY_AFTER = 8.0
TIMEOUT_S = 90.0
# Os demais formatos são reconhecidos pelo cabeçalho do arquivo.
_ENCODINGS = {".webm": "WEBM", ".mp4": "MP4", ".m4a": "MP4"}


def api_key() -> str:
    return os.environ.get("INWORLD_API_KEY", "").strip()


def _setting(name: str, default: str) -> str:
    return os.environ.get(name, "").strip() or default


def _post(url: str, body: dict[str, Any]) -> dict[str, Any]:
    import httpx

    key = api_key()
    if not key:
        raise RuntimeError("INWORLD_API_KEY não configurada")
    for delay in (*RETRY_DELAYS, None):
        resp = httpx.post(url, json=body, headers={"Authorization": f"Basic {key}"},
                          timeout=TIMEOUT_S, verify=shared_ssl_context())
        if resp.status_code not in (429, 503) or delay is None:
            break
        after = resp.headers.get("retry-after", "")
        time.sleep(min(float(after), MAX_RETRY_AFTER) if after.isdigit() else delay)
    if resp.status_code != 200:
        # Sem o corpo da resposta: ele pode repetir o texto enviado.
        reason = {401: "chave recusada", 403: "chave sem permissão",
                  429: "limite de uso ou crédito"}.get(resp.status_code, "pedido recusado")
        raise RuntimeError(f"HTTP {resp.status_code}: {reason}")
    data = resp.json()
    if not isinstance(data, dict):
        raise RuntimeError("resposta inválida")
    return data


def split_text(text: str, limit: int = CHUNK_CHARS) -> list[str]:
    """Divide em trechos de até ``limit`` caracteres, de preferência entre frases."""
    chunks: list[str] = []
    current = ""
    for sentence in re.split(r"(?<=[.!?…;:])\s+|\n+", text.strip()):
        words = [sentence] if len(sentence) <= limit else sentence.split()
        for word in words:
            pieces = [word[i:i + limit] for i in range(0, len(word), limit)]
            for piece in pieces:
                if current and len(current) + 1 + len(piece) > limit:
                    chunks.append(current)
                    current = piece
                else:
                    current = f"{current} {piece}" if current else piece
    if current:
        chunks.append(current)
    return chunks


def _synthesize_chunk(text: str) -> bytes:
    data = _post(TTS_URL, {
        "text": text,
        "voiceId": _setting("INWORLD_TTS_VOICE", "Heitor"),
        "modelId": _setting("INWORLD_TTS_MODEL", "inworld-tts-2"),
        "language": _setting("INWORLD_TTS_LANGUAGE", "pt-BR"),
        "applyTextNormalization": "ON",
        "audioConfig": {"audioEncoding": "LINEAR16", "sampleRateHertz": SAMPLE_RATE},
    })
    try:
        raw = base64.b64decode(data["audioContent"], validate=True)
        with wave.open(io.BytesIO(raw), "rb") as wav:
            if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, SAMPLE_RATE):
                raise ValueError("formato inesperado")
            frames = wav.readframes(wav.getnframes())
    except (KeyError, TypeError, ValueError, EOFError, wave.Error) as exc:
        raise RuntimeError("resposta sem áudio válido") from exc
    if not frames:
        raise RuntimeError("resposta de áudio vazia")
    return frames


def synthesize(text: str, dest: Path) -> None:
    """Grava ``text`` falado em ``dest`` (WAV mono 24 kHz)."""
    with ThreadPoolExecutor(max_workers=MAX_PARALLEL) as pool:
        futures = [pool.submit(_synthesize_chunk, chunk) for chunk in split_text(text)]
        try:
            parts = [future.result() for future in futures]
        except Exception:
            for future in futures:
                future.cancel()
            raise
    with wave.open(str(dest), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(b"".join(parts))


def transcribe(path: Path, model: str = "", language: str = "") -> dict[str, Any]:
    """Transcreve o arquivo; mesmo retorno dos demais providers de STT."""
    config = {"modelId": model or _setting("INWORLD_STT_MODEL", "inworld/inworld-stt-1"),
              "audioEncoding": _ENCODINGS.get(path.suffix.lower(), "AUTO_DETECT")}
    if language:
        config["language"] = language
    data = _post(STT_URL, {
        "transcribeConfig": config,
        "audioData": {"content": base64.b64encode(path.read_bytes()).decode("ascii")},
    })
    try:
        text = data["transcription"]["transcript"].strip()
    except (KeyError, TypeError, AttributeError) as exc:
        raise RuntimeError("resposta sem transcrição") from exc
    if not text:
        raise RuntimeError("transcrição vazia")
    return {"success": True, "transcript": text}
