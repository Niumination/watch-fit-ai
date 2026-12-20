"""Formatter: markdown -> kalimat + streaming yang TIDAK mengulang kalimat."""
from app import formatter


def test_strips_markdown_and_code_blocks():
    raw = "# Hasil\n\n**Deploy** sukses. ```bash\ngit push\n``` Lihat https://x.io"
    out = formatter.for_speech(raw)
    assert "**" not in out and "```" not in out and "https://" not in out
    assert "blok kode" in out


def test_streamer_waits_for_punctuation():
    st = formatter.SentenceStreamer()
    assert st.feed("Halo") == []
    assert st.feed(", ini tes. ") == ["Halo, ini tes."]


def test_streamer_never_repeats_a_sentence():
    """Regresi: dulu `take_sentence(parts)` selalu mengembalikan kalimat PERTAMA,
    jadi kalimat pembuka dibacakan ulang setiap chunk baru masuk."""
    st = formatter.SentenceStreamer()
    spoken: list[str] = []
    for chunk in ["Halo, ini tes pertama. ", "Ini kalimat kedua. ", "Ini kalimat ketiga. "]:
        spoken += st.feed(chunk)
    spoken += st.flush()
    assert spoken == [
        "Halo, ini tes pertama.",
        "Ini kalimat kedua.",
        "Ini kalimat ketiga.",
    ], spoken


def test_streamer_flushes_trailing_sentence_once():
    st = formatter.SentenceStreamer()
    assert st.feed("Jawaban tanpa titik di akhir") == []
    assert st.flush() == ["Jawaban tanpa titik di akhir"]
    assert st.flush() == []          # tidak boleh diulang


def test_streamer_stops_after_max_sentences():
    st = formatter.SentenceStreamer(max_sentences=2)
    out = st.feed("Satu. Dua. Tiga. Empat. Lima.")
    assert out == ["Satu.", "Dua."]
    assert st.done
    assert st.feed("Enam. ") == []   # sisa jawaban tetap dikirim sebagai teks, tidak dibacakan
    assert st.flush() == []


def test_streamer_ignores_markdown_leftovers():
    st = formatter.SentenceStreamer()
    assert st.feed("---\n\n\n. ") == []
    assert st.flush() == []
