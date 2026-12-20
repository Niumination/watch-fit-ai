"""
Voice Gateway — jembatan audio HP (jam) <-> AI agent.

Peran:
  WS biner (PCM16)  ->  VAD  ->  ASR  ->  Router  ->  Agent adapter  ->  VoiceFormatter  ->  TTS  ->  WS biner

Produksi: ganti bagian VAD/ASR/TTS dengan Pipecat (BSD-2) atau LiveKit Agents (Apache-2.0) —
struktur di file ini sengaja datar supaya mudah dipindahkan ke pipeline mereka.
Jalankan:  uvicorn app.main:app --host 0.0.0.0 --port 8080
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from urllib.parse import quote

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Query, UploadFile, File, Form
from fastapi.responses import JSONResponse, Response

from .adapters.base import AgentAdapter
from .adapters.echo import EchoAgent
from . import auth, tts, asr, formatter, registry, router, vad

log = logging.getLogger("gateway")
logging.basicConfig(level=logging.INFO)

MAX_UPLOAD_BYTES = 2_000_000        # ~60 dtk PCM16 16k mono
MAX_PENDING_TURNS = 4               # antrean giliran per sesi (cegah task menumpuk)


def _warn_config() -> None:
    """Peringatan startup untuk konfigurasi yang menghasilkan perilaku senyap/salah."""
    if auth.using_default_secret():
        log.warning(
            "GATEWAY_SECRET belum diset (memakai nilai default) — token sesi bisa dipalsukan. "
            "Set GATEWAY_SECRET sebelum dipakai di internet."
        )
    if not os.environ.get("DEVICE_TOKENS", "").strip():
        log.warning(
            "DEVICE_TOKENS kosong — semua perangkat akan ditolak 401. "
            "Format: DEVICE_TOKENS='and-abc123:rahasia,and-def456:rahasia2'"
        )
    asr_backend = (os.environ.get("ASR_BACKEND") or "stub").strip().lower()
    if asr_backend == "stub":
        log.warning("ASR_BACKEND=stub — transkripsi PALSU (teks stub), bukan suara user.")
    tts_backend = (os.environ.get("TTS_BACKEND") or "tone").strip().lower()
    if tts_backend in ("tone", "null"):
        log.warning("TTS_BACKEND=%s — jawaban tidak dibacakan (nada/hening).", tts_backend)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    _warn_config()
    yield


app = FastAPI(title="AgentCall Voice Gateway", version="1.1", lifespan=lifespan)


def build_agent(name: str, session_id: str) -> AgentAdapter:
    """Adapter dibuat dari config/agents.json (lihat app/registry.py)."""
    return registry.build(name)


@dataclass
class Session:
    ws: WebSocket
    device: str
    rate: int = 16_000
    agent_name: str = field(default_factory=lambda: registry.default_agent())
    agent: AgentAdapter | None = None
    speaking: bool = False            # TTS sedang diputar -> untuk gating barge-in
    muted: bool = False
    started_at: float = field(default_factory=time.time)
    turn_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    vad_engine: vad.BaseVad = field(default_factory=lambda: vad.create_vad(sample_rate=16_000))
    pending: set[asyncio.Task] = field(default_factory=set)

    def __post_init__(self):
        if self.rate != 16_000:
            self.vad_engine = vad.create_vad(sample_rate=self.rate)

    @property
    def frame_bytes(self) -> int:
        """20 ms PCM16 mono pada rate sesi (640 byte @16k, 320 byte @8k)."""
        return max(2, self.rate // 50) * 2

    def feed(self, chunk: bytes) -> bytes | None:
        """Proses per frame 20 ms — penting: satu pesan WS bisa berisi banyak frame."""
        if self.muted or not chunk:
            return None
        return self.vad_engine.feed(chunk)


@app.get("/healthz")
async def healthz():
    return {"ok": True}


@app.get("/health")
async def health():
    """Alias /healthz (dipakai Cloudflare/monitor yang menembak /health)."""
    return {"ok": True}


async def _read_limited(upload: UploadFile, limit: int) -> bytes | None:
    """Baca upload per potongan, berhenti begitu melewati batas (jangan OOM)."""
    buf = bytearray()
    while True:
        chunk = await upload.read(64 * 1024)
        if not chunk:
            return bytes(buf)
        buf.extend(chunk)
        if len(buf) > limit:
            return None


def _header_text(text: str) -> str:
    """Header HTTP wajib latin-1; transkrip berisi UTF-8 bebas (em dash, emoji, kutip melengkung).

    Kalau dikirim mentah, Starlette melempar UnicodeEncodeError -> 500. Jadi kita
    percent-encode UTF-8 (murni ASCII, lossless). Klien harus men-decode
    (Android: URLDecoder.decode; lihat app/protocol.md).
    """
    return quote(text, safe="")


@app.post("/ask-audio")
async def ask_audio(
    audio: UploadFile = File(...),
    device: str = Form(...),
    token: str = Form(...),
    agent: str = Form(""),
):
    """Jalur A: HP kirim WAV rekaman mic HP -> kembali WAV jawaban + teks.

    Auth sama seperti WS (device + token). Ukuran maks ~2 MB (~60 dtk @16k mono).
    Transkrip dikirim di header ``X-Transcript-In`` / ``X-Transcript-Out``
    dalam bentuk percent-encoded UTF-8.
    """
    if not auth.verify_device(device, token):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    raw = await _read_limited(audio, MAX_UPLOAD_BYTES)
    if raw is None:
        return JSONResponse({"error": "file terlalu besar (maks 2 MB)"}, status_code=413)
    pcm, rate = await _wav_to_pcm16(raw)
    if not pcm:
        return JSONResponse({"error": "format audio tak dikenal (kirim WAV/3GP/MP4)"}, status_code=415)

    try:
        text = await asr.transcribe(pcm, sample_rate=rate)
    except Exception as exc:
        log.warning("ASR gagal (%s)", exc)
        text = ""
    if not text.strip():
        text = "(tidak terdengar - coba lagi lebih dekat ke mic HP)"

    agent_name = agent or registry.default_agent()
    try:
        ag = build_agent(agent_name, session_id=f"{device}-{int(time.time())}")
    except Exception as exc:
        # Agent default mati (mis. OPENCODE_URL tak ada) — jangan 500 ke HP;
        # balas dengan echo supaya jalur audio tetap terbukti.
        log.warning("agent '%s' gagal dibangun (%s); pakai echo", agent_name, exc)
        ag = EchoAgent()
    spoken: list[str] = []
    try:
        async for chunk in ag.stream(text):
            spoken.append(chunk)
    except Exception as exc:
        log.warning("agent stream gagal (%s)", exc)
    finally:
        try:
            await ag.aclose()
        except Exception:
            pass
    full = formatter.for_speech(" ".join(spoken).strip()) or "Maaf, agent tidak menjawab."
    wav = await _pcm_text_to_wav(full)
    return Response(
        content=wav,
        media_type="audio/wav",
        headers={
            "X-Transcript-In": _header_text(text[:500]),
            "X-Transcript-Out": _header_text(full[:900]),
            "X-Transcript-Encoding": "percent-utf8",
        },
    )


def _to_mono_s16(raw: bytes, sampwidth: int, channels: int) -> bytes:
    """Konversi PCM sembarang (1/2/4 byte, mono/stereo) -> s16le mono murni stdlib.

    audioop dihapus di Python 3.13+, jadi konversi dibuat manual.
    """
    import array
    if sampwidth == 2:
        a = array.array("h")
        a.frombytes(raw[: len(raw) - (len(raw) % 2)])
        if a.itemsize != 2:
            a.byteswap()
        if channels >= 2 and len(a) >= 2:
            mono = array.array("h")
            for i in range(0, len(a) - 1, 2):
                mono.append((a[i] + a[i + 1]) // 2)
            return mono.tobytes()
        return a.tobytes()
    if sampwidth == 1:
        a = array.array("B")
        a.frombytes(raw)
        out = array.array("h", ((b - 128) * 256 for b in a))
        return out.tobytes()
    if sampwidth == 4:
        a = array.array("i")
        a.frombytes(raw[: len(raw) - (len(raw) % 4)])
        if a.itemsize != 4:
            a.byteswap()
        out = array.array("h", (max(-32768, min(32767, v >> 16)) for v in a))
        return out.tobytes()
    return raw


def _resample_linear(raw: bytes, src_rate: int, dst_rate: int) -> bytes:
    """Resampling linear sederhana (cukup untuk ASR; bukan kualitas hi-fi)."""
    import array
    a = array.array("h")
    a.frombytes(raw[: len(raw) - (len(raw) % 2)])
    if a.itemsize != 2:
        a.byteswap()
    n_in = len(a)
    if n_in < 2 or src_rate == dst_rate:
        return a.tobytes()
    n_out = max(1, int(n_in * dst_rate / src_rate))
    step = (n_in - 1) / (n_out - 1) if n_out > 1 else 0
    out = array.array("h")
    for j in range(n_out):
        pos = j * step
        i = int(pos)
        frac = pos - i
        lo = a[i]
        hi = a[min(i + 1, n_in - 1)]
        out.append(int(lo + (hi - lo) * frac))
    return out.tobytes()


def _decode_wav(raw: bytes) -> tuple[bytes, int] | None:
    """Coba baca WAV PCM langsung (tanpa ffmpeg). None kalau bukan WAV yang bisa diparse."""
    import io
    import wave
    if not (raw[:4] == b"RIFF" and raw[8:12] == b"WAVE"):
        return None
    try:
        with wave.open(io.BytesIO(raw), "rb") as w:
            rate = w.getframerate()
            n = w.getnchannels()
            samp = w.getsampwidth()
            frames = w.readframes(w.getnframes())
    except Exception:
        return None
    frames = _to_mono_s16(frames, samp, n)
    if rate != 16_000:
        frames = _resample_linear(frames, rate, 16_000)
        rate = 16_000
    return frames, rate


async def _wav_to_pcm16(raw: bytes) -> tuple[bytes, int]:
    """Decode WAV/3GP/MP4 via ffmpeg bila ada, else WAV PCM langsung.

    ffmpeg dijalankan sebagai subprocess async: memakai subprocess.run() di dalam
    handler async akan memblokir event loop (semua sesi lain ikut diam) sampai
    dekode selesai.
    """
    import shutil
    parsed = _decode_wav(raw)
    if parsed is not None:
        return parsed

    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        return b"", 0

    proc = None
    try:
        proc = await asyncio.create_subprocess_exec(
            ffmpeg, "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
            "-ac", "1", "-ar", "16000", "-f", "s16le", "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(raw), timeout=30)
    except Exception as exc:                      # termasuk asyncio.TimeoutError
        log.warning("ffmpeg gagal/timeout (%s)", exc)
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except Exception:
                pass
        return b"", 0
    if proc.returncode != 0 or not out:
        return b"", 0
    return out, 16_000


def _tone_beep() -> bytes:
    """Nada 880 Hz 300 ms + hentian, sebagai bukti audio terkirim bila TTS mati."""
    import math
    n = int(16_000 * 0.3)
    frames = bytearray()
    for i in range(n):
        v = int(9000 * math.sin(2 * math.pi * 880 * i / 16_000))
        frames += v.to_bytes(2, "little", signed=True)
    return bytes(frames) + b"\x00" * int(16_000 * 0.1)


async def _pcm_text_to_wav(text: str) -> bytes:
    """TTS sesuai backend aktif -> WAV 16k mono (format jam-friendly)."""
    import io
    import wave
    chunks: list[bytes] = []
    try:
        async for pcm in tts.stream_pcm16(text, sample_rate=16_000):
            if pcm:
                chunks.append(pcm)
    except Exception as exc:
        # Backend TTS mati (piper tak terpasang / edge 403 / kunci habis) —
        # jangan bikin whole request 500; kirim nada pengganti + transkrip tetap ada.
        log.warning("TTS gagal (%s); pakai nada pengganti", exc)
    pcm = b"".join(chunks) or _tone_beep()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16_000)
        w.writeframes(pcm)
    return buf.getvalue()


@app.get("/rtc/token")
async def rtc_token(device: str = Query(...), token: str = Query(...)):
    """Token sesi pendek (15 menit). Di produksi pakai JWT bertanda tangan + refresh."""
    if not auth.verify_device(device, token):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    return {"token": auth.issue_session_token(device), "ttl": 900}


async def _send_text(s: Session, payload: dict) -> None:
    try:
        await s.ws.send_text(json.dumps(payload))
    except Exception as exc:                     # klien sudah pergi — jangan bikin turn meledak
        log.debug("gagal kirim teks ke %s: %s", s.device, exc)


async def _send_state(s: Session, value: str) -> None:
    await _send_text(s, {"t": "state", "v": value})


async def _swap_agent(s: Session, name: str) -> None:
    """Ganti adapter agent dan tutup yang lama (cegah kebocoran httpx.AsyncClient)."""
    old = s.agent
    s.agent = build_agent(name, session_id=f"{s.device}-{int(time.time())}")
    s.agent_name = name
    if old is not None and old is not s.agent:
        try:
            await old.aclose()
        except Exception as exc:
            log.debug("aclose adapter lama gagal: %s", exc)


def _log_task_result(task: asyncio.Task) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("tugas giliran gagal tak tertangani: %s", exc, exc_info=exc)


@app.websocket("/ws")
async def ws_voice(ws: WebSocket, token: str = Query(default="")):
    device = auth.device_from_token(token) or auth.device_from_header(ws)
    if device is None:
        await ws.close(code=4401)
        return
    await ws.accept()

    s = Session(ws=ws, device=device)
    await _swap_agent(s, s.agent_name)
    log.info("session open device=%s agent=%s", device, s.agent_name)

    def spawn_turn(pcm: bytes) -> None:
        """Jalankan satu giliran di background task — referensinya WAJIB disimpan.

        Task yang tidak direferensikan bisa di-GC di tengah jalan, dan exception-nya
        hilang tanpa jejak. Lihat asyncio docs: "Save a reference to the result".
        """
        if len(s.pending) >= MAX_PENDING_TURNS:
            log.warning("antrean giliran penuh (device=%s); audio terbaru diabaikan", device)
            return
        task = asyncio.create_task(handle_turn(s, pcm))
        s.pending.add(task)
        task.add_done_callback(s.pending.discard)
        task.add_done_callback(_log_task_result)

    try:
        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                break

            if (data := msg.get("bytes")) is not None:
                utt = s.feed(data)
                if utt:
                    spawn_turn(utt)
                continue

            raw_text = msg.get("text")
            if not raw_text:
                continue
            try:
                ctrl = json.loads(raw_text)
            except (json.JSONDecodeError, TypeError):
                log.debug("frame teks tidak valid dari %s: %r", device, raw_text[:80])
                continue
            kind = ctrl.get("t")

            if kind == "hello":
                s.rate = int(ctrl.get("rate", 16_000))
                s.vad_engine = vad.create_vad(sample_rate=s.rate)
                await _swap_agent(s, ctrl.get("agent") or registry.default_agent())
                await _send_state(s, "listening")
            elif kind == "mute":
                s.muted = bool(ctrl.get("on"))
            elif kind == "end":
                break
            elif kind == "interrupt":         # barge-in eksplisit dari HP (mis. tombol di jam)
                s.speaking = False
            # "voice"/"level" belum dipakai (lihat app/protocol.md)
    except WebSocketDisconnect:
        pass
    finally:
        for task in list(s.pending):
            task.cancel()
        if s.pending:
            await asyncio.gather(*s.pending, return_exceptions=True)
        if s.agent:
            try:
                await s.agent.aclose()
            except Exception as exc:
                log.debug("aclose adapter gagal: %s", exc)
        log.info("session close device=%s dur=%.0fs", device, time.time() - s.started_at)


async def handle_turn(s: Session, pcm: bytes) -> None:
    """Satu giliran percakapan. Target: suara pertama keluar < 1,2 s."""
    # BARGE-IN: user mulai bicara -> hentikan TTS yang sedang jalan seketika.
    s.speaking = False
    async with s.turn_lock:
        await _handle_turn(s, pcm)


async def _handle_turn(s: Session, pcm: bytes) -> None:
    """Bungkus satu giliran dengan penanganan error.

    Sebelumnya satu exception (ASR down, agent timeout, ffmpeg mati) membuat
    giliran mati diam-diam: klien hanya melihat state "thinking" selamanya.
    Sekarang klien selalu menerima {"t":"error"} + state kembali ke "listening".
    """
    t0 = time.time()
    try:
        await _run_turn(s, pcm)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.exception("giliran gagal: %s", exc)
        await _send_text(s, {"t": "error", "msg": f"Gateway gagal memproses giliran ({type(exc).__name__})."})
    finally:
        if not s.speaking:                 # jangan menimpa "speaking" milik giliran lain
            await _send_state(s, "listening")
        log.info("turn done in %.0f ms", (time.time() - t0) * 1000)


async def _run_turn(s: Session, pcm: bytes) -> None:
    await _send_state(s, "thinking")

    # 1) ASR (streaming di produksi; di sini batch per giliran)
    text = await asr.transcribe(pcm, sample_rate=s.rate)
    if not text.strip():
        return
    await _send_text(s, {"t": "partial", "text": text})
    log.info("ASR: %s", text)

    # 1b) Router: "pindah ke deepseek", "pakai opencode", dst.
    try:
        _, specs = registry.load_specs()
    except Exception:
        specs = []
    decision = router.route(text, specs, current=s.agent_name)

    if decision.meta:
        await speak(s, f"Sedang memakai agent {s.agent_name}.")
        await _send_text(s, {"t": "final", "text": f"agent aktif: {s.agent_name}"})
        return

    if decision.switch_to is not None:
        await _swap_agent(s, decision.switch_to.id)
        await _send_text(s, {"t": "agent", "id": s.agent_name,
                             "label": decision.switch_to.label})
        log.info("router: ganti agent -> %s", s.agent_name)
        text = decision.rest or f"Baik, sekarang memakai {decision.switch_to.label}."
        if not decision.rest:
            await speak(s, text)
            await _send_text(s, {"t": "final", "text": text})
            return

    # 2) Agent — kirim, lalu bacakan per kalimat selama masih streaming
    chunks: list[str] = []
    streamer = formatter.SentenceStreamer()
    async for chunk in s.agent.stream(text):
        chunks.append(chunk)
        for sentence in streamer.feed(chunk):
            await speak(s, sentence)

    # 3) Sisa kalimat (yang belum dibacakan) + versi teks penuh untuk jam
    for sentence in streamer.flush():
        await speak(s, sentence)

    full = " ".join(chunks).strip()
    await _send_text(s, {"t": "final", "text": full[:900]})


async def speak(s: Session, text: str) -> None:
    text = formatter.for_speech(text)
    if not text:
        return
    s.speaking = True
    await _send_state(s, "speaking")
    try:
        async for pcm in tts.stream_pcm16(text, sample_rate=s.rate):
            if not s.speaking:                 # barge-in: hentikan seketika
                break
            await s.ws.send_bytes(pcm)
    finally:
        s.speaking = False
