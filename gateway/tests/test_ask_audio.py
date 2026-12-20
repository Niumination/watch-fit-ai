"""Jalur A (`POST /ask-audio`) — sebelumnya NOL test padahal ini jalur produksi.

Yang dijaga di sini:
  * auth device wajib
  * batas ukuran upload (dulu dibaca penuh dulu -> OOM)
  * WAV valid -> WAV jawaban
  * transkrip non-ASCII tidak lagi membuat 500 (header HTTP wajib latin-1)
"""
import io
import urllib.parse
import wave

import pytest
from fastapi.testclient import TestClient

from app.main import app

DEVICE = "test-dev"
TOKEN = "rahasia"


def wav_bytes(rate: int = 16_000, secs: float = 0.2, amp: int = 8_000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        n = int(rate * secs)
        w.writeframes(b"".join(amp.to_bytes(2, "little", signed=True) for _ in range(n)))
    return buf.getvalue()


def post_audio(data: dict, name: str = "a.wav", content: bytes | None = None, mime: str = "audio/wav"):
    client = TestClient(app)
    return client.post(
        "/ask-audio",
        data=data,
        files={"audio": (name, content if content is not None else wav_bytes(), mime)},
    )


def test_rejects_unknown_device():
    r = post_audio({"device": DEVICE, "token": "salah"})
    assert r.status_code == 401


def test_returns_wav_and_percent_encoded_transcript():
    r = post_audio({"device": DEVICE, "token": TOKEN, "agent": "echo"})
    assert r.status_code == 200
    assert r.headers["content-type"] == "audio/wav"
    assert r.content[:4] == b"RIFF"

    raw_in = r.headers["X-Transcript-In"]
    raw_in.encode("ascii")                     # header WAJIB ASCII, kalau tidak -> UnicodeEncodeError
    assert r.headers["X-Transcript-Encoding"] == "percent-utf8"
    assert "tes satu dua tiga" in urllib.parse.unquote(raw_in)
    assert r.headers["X-Transcript-Out"]


def test_non_ascii_transcript_does_not_500(monkeypatch):
    """Regresi: em dash/emoji di header membuat Starlette melempar UnicodeEncodeError."""
    monkeypatch.setenv("STUB_ASR_TEXT", "tes — dengan em dash ✨ dan kutip “melengkung”")
    r = post_audio({"device": DEVICE, "token": TOKEN, "agent": "echo"})
    assert r.status_code == 200
    raw_in = r.headers["X-Transcript-In"]
    raw_in.encode("ascii")                     # tidak boleh ada byte non-ASCII
    assert "em dash ✨" in urllib.parse.unquote(raw_in)


def test_too_large_upload_is_rejected_before_decoding():
    big = b"\x00" * 2_100_000
    r = post_audio({"device": DEVICE, "token": TOKEN}, content=big, mime="audio/wav")
    assert r.status_code == 413


def test_unknown_audio_format_is_415():
    r = post_audio({"device": DEVICE, "token": TOKEN}, content=b"bukan audio sama sekali")
    assert r.status_code == 415


@pytest.mark.parametrize("rate", [8_000, 16_000, 44_100])
def test_accepts_various_wav_rates(rate):
    r = post_audio({"device": DEVICE, "token": TOKEN}, content=wav_bytes(rate=rate))
    assert r.status_code == 200
    assert r.content[:4] == b"RIFF"
