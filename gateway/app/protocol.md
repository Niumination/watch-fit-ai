# Protokol wire HP ⇄ Gateway (v1)

Tujuan: sesedikit mungkin event, supaya mudah juga diimplementasikan di klien lain (web, iOS).

## Transport
`wss://voice.domainmu.com/ws?token=<session_token>` — HTTP/1.1 upgrade.
Header opsional: `Authorization: Bearer <session_token>`.

## HP → Gateway

| Frame | Isi |
|---|---|
| **binary** | PCM16 **little-endian**, mono, `rate` Hz (8000 atau 16000), frame 20 ms (320 / 640 byte) |
| text | `{"t":"hello","agent":"opencode","rate":16000,"device":"pixel-8"}` |
| text | `{"t":"mute","on":true}` |
| text | `{"t":"interrupt"}` — user menekan tombol saat AI bicara (barge-in eksplisit) |
| text | `{"t":"end"}` — tutup sesi |

## Gateway → HP

| Frame | Isi |
|---|---|
| **binary** | PCM16 LE mono, `rate` Hz — langsung putar ke `AudioTrack` (USAGE_VOICE_COMMUNICATION) |
| text | `{"t":"state","v":"listening\|thinking\|speaking"}` — dipakai untuk UI/getar di jam |
| text | `{"t":"partial","text":"..."}` — transkrip sementara user |
| text | `{"t":"final","text":"..."}` — jawaban teks lengkap (ditampilkan di jam, disimpan) |
| text | `{"t":"agent","id":"omb","label":"openmausbot (ZB)"}` — dikirim setelah perintah ganti agent |
| text | `{"t":"error","msg":"..."}` | giliran gagal (ASR/agent/TTS error) — klien tetap dapat state `listening` sesudahnya |

## Aturan yang disepakati

1. **Satu sesi = satu panggilan.** Tutup kapan pun tanpa negosiasi (`{"t":"end"}` lalu close 1000).
2. **Barge-in**: gateway berhenti mengirim binary dalam ≤ 100 ms setelah mendeteksi suara user
   atau menerima `interrupt`. HP tidak perlu memberi tahu selain frame audio.
3. **Rate** ditentukan HP (hasil SCO). Gateway wajib me-resample TTS ke rate itu.
4. Semua teks UTF-8. Tidak ada audio terenkripsi tambahan — TLS sudah cukup.
5. Versi protokol dinaikkan kalau ada field wajib baru; klien lama harus tetap jalan.
6. Frame teks yang tidak dikenal/tidak valid diabaikan (jangan memutus sesi).
   `{"t":"voice","level":N}` dari HP saat ini **diabaikan** gateway (belum dipakai).

## Jalur A: `POST /ask-audio` (multipart)

| Bagian | Isi |
|---|---|
| form `device` | device id (sama seperti `hello.device`) |
| form `token` | device secret (bukan session token) |
| form `agent` | opsional; default `DEFAULT_AGENT` |
| file `audio` | WAV/3GP/MP4; maksimal 2 MB (lebih dari itu -> `413`) |

Balasan: `audio/wav` 16 kHz mono + header transkrip. **Header HTTP wajib latin-1**,
jadi teks dikirim sebagai **percent-encoded UTF-8**:

| Header | Isi |
|---|---|
| `X-Transcript-In` | transkrip user, percent-encoded UTF-8 (`urllib.parse.quote`), maks 500 char |
| `X-Transcript-Out` | jawaban yang dibacakan, percent-encoded UTF-8, maks 900 char |
| `X-Transcript-Encoding` | selalu `percent-utf8` |

Klien wajib men-decode (Android: `URLDecoder.decode(value, "UTF-8")`). Kalau dikirim
mentah, byte non-latin-1 (em dash, emoji, kutip melengkung) membuat gateway error 500 —
ini regresi yang pernah terjadi dan sekarang dijaga `tests/test_ask_audio.py`.
