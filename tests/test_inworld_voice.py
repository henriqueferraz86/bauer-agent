"""Voz da Inworld (sprint 104): fala e transcrição, só por escolha explícita."""
from __future__ import annotations

import base64
import io
import wave

import httpx
import pytest

from bauer import inworld_voice as iw
from bauer import model_router, transcription, tts, voice_session


def _wav(frames: bytes = b"\x01\x00" * 50, rate: int = iw.SAMPLE_RATE) -> str:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(frames)
    return base64.b64encode(buffer.getvalue()).decode()


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for name in ("TTS_PROVIDER", "INWORLD_TTS_VOICE", "INWORLD_TTS_MODEL", "INWORLD_TTS_LANGUAGE",
                 "INWORLD_STT_MODEL", "OPENAI_API_KEY", "GOOGLE_TTS_API_KEY", "GOOGLE_API_KEY",
                 "OPENROUTER_API_KEY", "GROQ_API_KEY", "DEEPGRAM_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BAUER_TTS_PROVIDER", "inworld")
    monkeypatch.setenv("STT_PROVIDER", "inworld")
    monkeypatch.setenv("INWORLD_API_KEY", "Y2hhdmU=")
    monkeypatch.setattr(iw.time, "sleep", lambda _s: None)


def _post(monkeypatch, handler):
    calls = []

    def fake(url, **kwargs):
        calls.append((url, kwargs))
        return handler(kwargs["json"], len(calls))
    monkeypatch.setattr(httpx, "post", fake)
    return calls


def test_fala_longa_sai_na_ordem_e_em_wav(monkeypatch, tmp_path):
    def handler(body, _n):
        return httpx.Response(200, json={"audioContent": _wav(body["text"].encode("utf-16-le"))})
    calls = _post(monkeypatch, handler)
    texto = " ".join(f"Esta é a frase número {i} da resposta." for i in range(30))
    out = tts.synthesize_speech(texto, tmp_path / "a.wav")
    assert out["success"] and out["provider"] == "inworld"
    assert len(calls) > 1
    with wave.open(out["path"], "rb") as wav:
        assert (wav.getnchannels(), wav.getframerate()) == (1, 24000)
        falado = wav.readframes(wav.getnframes()).decode("utf-16-le")
    assert falado.replace(" ", "") == texto.replace(" ", "")
    url, kwargs = calls[0]
    assert url.startswith("https://api.inworld.ai/")
    assert kwargs["headers"]["Authorization"] == "Basic Y2hhdmU="
    assert (kwargs["json"]["voiceId"], kwargs["json"]["language"]) == ("Heitor", "pt-BR")


@pytest.mark.parametrize("texto", ["a" * 1000, "palavra " * 200, "Oi. " * 300, "Linha\n\noutra"])
def test_divisao_respeita_o_limite_sem_perder_texto(texto):
    partes = iw.split_text(texto)
    assert all(0 < len(p) <= iw.CHUNK_CHARS for p in partes)
    assert "".join("".join(partes).split()) == "".join(texto.split())


@pytest.mark.parametrize(("nome", "formato"), [
    ("v.webm", "WEBM"), ("v.m4a", "MP4"), ("v.ogg", "AUTO_DETECT"), ("v.wav", "AUTO_DETECT")])
def test_transcreve_os_formatos_do_painel_e_do_telegram(monkeypatch, tmp_path, nome, formato):
    calls = _post(monkeypatch, lambda *_: httpx.Response(200, json={"transcription": {"transcript": " Olá "}}))
    (tmp_path / nome).write_bytes(b"audio")
    out = transcription.transcribe_audio(tmp_path / nome)
    assert (out["success"], out["transcript"], out["provider"]) == (True, "Olá", "inworld")
    body = calls[0][1]["json"]
    assert body["transcribeConfig"] == {"modelId": "inworld/inworld-stt-1", "audioEncoding": formato,
                                        "language": "pt"}
    assert base64.b64decode(body["audioData"]["content"]) == b"audio"


def test_silencio_nao_vira_erro(monkeypatch, tmp_path):
    _post(monkeypatch, lambda *_: httpx.Response(200, json={"transcription": {"transcript": ""}}))
    (tmp_path / "v.webm").write_bytes(b"audio")
    assert transcription.transcribe_audio(tmp_path / "v.webm")["no_speech"] is True


def test_limite_de_uso_tenta_de_novo(monkeypatch, tmp_path):
    calls = _post(monkeypatch, lambda _b, n: httpx.Response(429) if n == 1 else
                  httpx.Response(200, json={"audioContent": _wav()}))
    assert tts.synthesize_speech("Oi", tmp_path / "a.wav")["success"]
    assert len(calls) == 2


@pytest.mark.parametrize("status", [401, 429, 500])
def test_erro_nao_expoe_texto_nem_chave(monkeypatch, tmp_path, status):
    _post(monkeypatch, lambda body, _n: httpx.Response(status, text=f"eco: {body['text']}"))
    out = tts.synthesize_speech("segredo do usuario", tmp_path / "a.wav")
    assert not out["success"] and f"HTTP {status}" in out["error"]
    assert "segredo" not in out["error"] and "Y2hhdmU=" not in out["error"]


@pytest.mark.parametrize("corpo", [{}, {"audioContent": "???"}, {"audioContent": _wav(rate=8000)},
                                   {"audioContent": _wav(b"")}])
def test_audio_invalido_e_recusado(monkeypatch, tmp_path, corpo):
    _post(monkeypatch, lambda *_: httpx.Response(200, json=corpo))
    assert not tts.synthesize_speech("Oi", tmp_path / "a.wav")["success"]


def test_sem_chave_explica_e_nao_chama_a_rede(monkeypatch, tmp_path):
    monkeypatch.delenv("INWORLD_API_KEY")
    calls = _post(monkeypatch, lambda *_: httpx.Response(200))
    (tmp_path / "v.ogg").write_bytes(b"audio")
    assert "INWORLD_API_KEY" in tts.synthesize_speech("Oi", tmp_path / "a.wav")["error"]
    assert "INWORLD_API_KEY" in transcription.transcribe_audio(tmp_path / "v.ogg")["error"]
    assert tts.available_tts_provider() is None and transcription.available_stt_provider() is None
    assert not calls


def test_auto_e_modo_local_nao_usam_a_inworld(monkeypatch, tmp_path):
    calls = _post(monkeypatch, lambda *_: httpx.Response(200))
    (tmp_path / "v.ogg").write_bytes(b"audio")
    monkeypatch.setattr(model_router, "local_only_active", lambda: True)
    assert not tts.synthesize_speech("Oi", tmp_path / "a.wav")["success"]
    assert not transcription.transcribe_audio(tmp_path / "v.ogg")["success"]
    monkeypatch.setattr(model_router, "local_only_active", lambda: False)
    monkeypatch.setenv("BAUER_TTS_PROVIDER", "auto")
    monkeypatch.setenv("STT_PROVIDER", "auto")
    monkeypatch.setattr(tts, "_coqui_tts_available", lambda: False)
    monkeypatch.setattr(transcription, "_faster_whisper_available", lambda: False)
    assert tts.available_tts_provider() is None and transcription.available_stt_provider() is None
    assert not calls


def test_conversa_por_voz_toca_o_audio(monkeypatch):
    _post(monkeypatch, lambda *_: httpx.Response(200, json={"audioContent": _wav()}))
    tocado = []
    monkeypatch.setattr(voice_session, "play_audio", lambda path, **_k: tocado.append(path.read_bytes()[:4]))
    monkeypatch.setattr(voice_session.BargeInController, "from_environment", lambda _e: None)
    voice_session.speak_response("Olá", client=None)
    assert tocado == [b"RIFF"]


def test_resposta_longa_cabe_na_inworld_mas_tem_teto(monkeypatch, tmp_path):
    calls = _post(monkeypatch, lambda *_: httpx.Response(200, json={"audioContent": _wav()}))
    assert tts.synthesize_speech("Uma frase comum. " * 265, tmp_path / "a.wav")["success"]
    feitas = len(calls)
    out = tts.synthesize_speech("a" * (tts.INWORLD_MAX_TEXT_CHARS + 1), tmp_path / "a.wav")
    assert "excede" in out["error"] and len(calls) == feitas
    monkeypatch.setenv("BAUER_TTS_PROVIDER", "openai")
    assert "4096" in tts.synthesize_speech("a" * 4097, tmp_path / "a.wav")["error"]
