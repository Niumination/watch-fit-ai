"""Dekode audio Jalur A: PCM -> mono/s16, WAV 8k/44k1 -> 16k, resample linear."""
import io
import struct
import wave

from app import main


def pcm(samples) -> bytes:
    return b"".join(struct.pack("<h", s) for s in samples)


def test_stereo_is_downmixed_to_mono():
    stereo = pcm([1000, -1000, 2000, -2000])         # 2 frame stereo
    mono = main._to_mono_s16(stereo, sampwidth=2, channels=2)
    assert len(mono) == len(stereo) // 2
    assert struct.unpack("<2h", mono) == (0, 0)


def test_8bit_is_scaled_to_16bit():
    out = main._to_mono_s16(bytes([0, 128, 255]), sampwidth=1, channels=1)
    assert len(out) == 6
    lo, mid, hi = struct.unpack("<3h", out)
    assert lo < mid < hi and mid == 0


def test_32bit_is_truncated_to_16bit():
    out = main._to_mono_s16(struct.pack("<i", 65536 * 3), sampwidth=4, channels=1)
    assert struct.unpack("<h", out)[0] == 3


def test_resample_doubles_length_when_upsampling():
    src = pcm([1000] * 800)                          # 800 sampel @8k = 0,1 s
    out = main._resample_linear(src, 8_000, 16_000)
    assert abs(len(out) // 2 - 1600) < 4


def test_resample_is_noop_at_same_rate():
    src = pcm([1000, -1000] * 10)
    assert main._resample_linear(src, 16_000, 16_000) == src


def wav(rate: int, secs: float = 0.1) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm([1000] * int(rate * secs)))
    return buf.getvalue()


def test_decode_wav_normalises_to_16k_mono():
    pcm16, rate = main._decode_wav(wav(8_000))
    assert rate == 16_000
    assert abs(len(pcm16) // 2 - 1600) < 40


def test_decode_wav_returns_none_for_non_wav():
    assert main._decode_wav(b"ID3\x03\x00\x00\x00") is None
