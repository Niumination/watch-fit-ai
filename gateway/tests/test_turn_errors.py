"""Giliran yang gagal harus terlihat oleh klien, bukan menggantung di 'thinking'."""
import json

from app import asr, main


class FakeWs:
    def __init__(self):
        self.events: list[dict] = []
        self.audio_frames = 0

    async def send_text(self, payload: str):
        self.events.append(json.loads(payload))

    async def send_bytes(self, payload: bytes):
        self.audio_frames += 1


def make_session(agent: str = "echo") -> main.Session:
    s = main.Session(ws=FakeWs(), device="test")
    s.agent = main.build_agent(agent, "test")
    return s


async def fake_transcribe(text: str):
    async def _fn(pcm, sample_rate=16_000, lang="id"):
        return text
    return _fn


async def test_asr_failure_emits_error_and_returns_to_listening(monkeypatch):
    async def boom(*args, **kwargs):
        raise RuntimeError("ASR provider down")

    monkeypatch.setattr(asr, "transcribe", boom)
    s = make_session()
    await main._handle_turn(s, b"\x00\x00" * 320)

    kinds = [e["t"] for e in s.ws.events]
    assert "error" in kinds, s.ws.events
    assert s.ws.events[-1] == {"t": "state", "v": "listening"}, s.ws.events


async def test_agent_failure_emits_error(monkeypatch):
    class BrokenAgent:
        name = "broken"

        async def stream(self, text):
            yield ""
            raise RuntimeError("agent mati")

        async def aclose(self):
            pass

    monkeypatch.setattr(asr, "transcribe", await fake_transcribe("halo, cek status deploy"))
    s = make_session()
    s.agent = BrokenAgent()
    await main._handle_turn(s, b"\x00\x00" * 320)

    assert any(e["t"] == "error" for e in s.ws.events), s.ws.events
    assert s.ws.events[-1] == {"t": "state", "v": "listening"}, s.ws.events


async def test_happy_turn_speaks_each_sentence_once():
    """Regresi bug #2: kalimat pembuka tidak boleh dibacakan berulang."""
    s = make_session()
    await main._handle_turn(s, b"\x00\x00" * 320)

    finals = [e for e in s.ws.events if e["t"] == "final"]
    assert finals and "Saya mendengar" in finals[0]["text"]
    states = [e["v"] for e in s.ws.events if e["t"] == "state"]
    assert states[0] == "thinking" and states[-1] == "listening"
    assert s.ws.audio_frames > 0


async def test_long_answer_only_speaks_max_sentences():
    """Agent cerewet tidak boleh dibacakan penuh; teks lengkap tetap dikirim ke jam."""
    from app import formatter

    class LongAgent:
        name = "long"

        async def stream(self, text):
            for sentence in ["Satu. ", "Dua. ", "Tiga. ", "Empat. ", "Lima. ", "Enam. "]:
                yield sentence

        async def aclose(self):
            pass

    s = make_session()
    s.agent = LongAgent()
    await main._handle_turn(s, b"\x00\x00" * 320)

    speaking = [e for e in s.ws.events if e["t"] == "state" and e["v"] == "speaking"]
    assert len(speaking) == formatter.MAX_SENTENCES, [e for e in s.ws.events]
    finals = [e for e in s.ws.events if e["t"] == "final"]
    assert finals and "Enam." in finals[0]["text"]
