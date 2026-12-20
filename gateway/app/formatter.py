"""Mengubah output agent (markdown/kode/panjang) menjadi kalimat yang enak didengar.

Ini bagian yang membuat "bicara dengan agent coding" terasa wajar:
agent boleh menulis 500 baris, yang dibacakan tetap 2-4 kalimat + tawaran detail.
"""
from __future__ import annotations

import os
import re


def _max_sentences_from_env(default: int = 4) -> int:
    try:
        return max(1, int(os.environ.get("VOICE_MAX_SENTENCES", str(default))))
    except (TypeError, ValueError):
        return default


MAX_SENTENCES = _max_sentences_from_env()

_CLEAN = [
    (re.compile(r"```.*?```", re.S), " (ada blok kode, lihat di HP) "),
    (re.compile(r"`([^`]+)`"), r"\1"),
    (re.compile(r"!?\[([^\]]*)\]\([^)]*\)"), r"\1"),
    (re.compile(r"^[#>*\-+]+\s*", re.M), ""),
    (re.compile(r"\*\*|__|\*|_"), ""),
    (re.compile(r"https?://\S+"), " tautan "),
    (re.compile(r"\s+"), " "),
]

# Batas kalimat: tanda baca diikuti spasi (bukan di akhir buffer — itu urusan flush()).
_SENTENCE_END = re.compile(r"(?<=[.!?…])\s+")
_SPEAKABLE = re.compile(r"[0-9A-Za-zÀ-ÿ]")


def for_speech(text: str) -> str:
    for rx, rep in _CLEAN:
        text = rx.sub(rep, text)
    return text.strip()


class SentenceStreamer:
    """Ubah teks streaming agent menjadi kalimat siap-TTS, **tiap kalimat sekali**.

    Kenapa kelas, bukan fungsi: versi lama (``take_sentence(parts)``) selalu
    mengembalikan kalimat PERTAMA dari seluruh buffer yang sudah terkumpul,
    sehingga kalimat pembuka dibacakan ulang setiap chunk baru datang, lalu
    ``flush()`` membacakannya sekali lagi. Kelas ini menyimpan sisa buffer yang
    belum dibacakan, jadi total kalimat yang keluar = jumlah kalimat asli
    (dibatasi ``max_sentences`` supaya agent yang cerewet tidak dibacakan penuh).
    """

    def __init__(self, max_sentences: int | None = None, min_chars: int = 2):
        self.max_sentences = max(1, MAX_SENTENCES if max_sentences is None else max_sentences)
        self.min_chars = min_chars
        self._buf = ""
        self.sentences_emitted = 0

    @property
    def done(self) -> bool:
        """True bila kuota kalimat sudah habis (sisa jawaban tetap dikirim sebagai teks)."""
        return self.sentences_emitted >= self.max_sentences

    def feed(self, chunk: str) -> list[str]:
        """Tambahkan potongan teks baru; kembalikan kalimat yang sudah lengkap."""
        if self.done:
            return []
        self._buf += chunk or ""
        out: list[str] = []
        while not self.done:
            m = _SENTENCE_END.search(self._buf)
            if m is None:
                break
            raw, self._buf = self._buf[: m.start() + 1], self._buf[m.end():]
            spoken = self._accept(raw)
            if spoken:
                out.append(spoken)
        if self.done:
            self._buf = ""
        return out

    def flush(self) -> list[str]:
        """Keluarkan sisa buffer (kalimat terakhir tanpa tanda titik) sebagai satu kalimat."""
        if self.done:
            return []
        raw, self._buf = self._buf, ""
        spoken = self._accept(raw)
        return [spoken] if spoken else []

    def _accept(self, raw: str) -> str | None:
        spoken = for_speech(raw).strip()
        if len(spoken) < self.min_chars:
            return None
        if not _SPEAKABLE.search(spoken):
            return None            # mis. sisa markdown: "---" / "•••"
        self.sentences_emitted += 1
        return spoken
