package id.agentcall

import android.content.Context
import android.media.MediaRecorder
import android.os.Build
import android.util.Log
import java.io.File
import java.util.concurrent.TimeUnit
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.MultipartBody
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.asRequestBody

/**
 * Jalur A: mic HP -> gateway /ask-audio -> file jawaban -> P2P ke jam.
 *
 * Dipicu dari app jam ({cmd:ask}) atau tombol di HP. Merekam N detik dari
 * mic HP (bukan SCO — HFP mati di perangkat ini), mengirim rekaman ke gateway,
 * menerima WAV jawaban, meneruskannya ke jam via Wear Engine file transfer.
 *
 * Catatan format: MediaRecorder menghasilkan **MP4/AAC**, bukan WAV, jadi file
 * rekaman dinamai `.m4a` dan dikirim sebagai `audio/mp4` (gateway mendekode lewat
 * ffmpeg). Rekaman adalah data pribadi: file dihapus setelah request selesai.
 */
object WatchVoiceRelay {

    private const val TAG = "WatchVoiceRelay"

    private val http = OkHttpClient.Builder()
        .connectTimeout(15, TimeUnit.SECONDS)
        .readTimeout(60, TimeUnit.SECONDS)
        .writeTimeout(60, TimeUnit.SECONDS)
        .build()

    /**
     * Rekam [secs] detik dari mic HP (MP4/AAC), kirim ke gateway,
     * kembalikan Pair(wavJawaban, transkripMasuk).
     */
    suspend fun askOnce(
        ctx: Context,
        secs: Int = 8,
        agent: String = Config.defaultAgent,
    ): Pair<ByteArray, String> = withContext(Dispatchers.IO) {
        val secret = TokenStore.getDeviceSecret(ctx)
        if (secret.isBlank()) throw IllegalStateException("device secret kosong — isi di TokenStore dulu")
        val device = Config.deviceId(ctx)

        val recording = recordMic(ctx, secs)
        try {
            val body = MultipartBody.Builder().setType(MultipartBody.FORM)
                .addFormDataPart("device", device)
                .addFormDataPart("token", secret)
                .addFormDataPart("agent", agent)
                .addFormDataPart(
                    "audio", recording.name,
                    recording.asRequestBody("audio/mp4".toMediaType()))
                .build()
            val req = Request.Builder()
                .url(Config.gatewayUrl.replaceFirst("wss://", "https://").replaceFirst("/ws", "/ask-audio"))
                .post(body)
                .build()
            val resp = http.newCall(req).execute()
            Log.i(TAG, "askOnce: POST ${req.url} -> ${resp.code}")
            resp.use {
                if (!it.isSuccessful) throw IllegalStateException("gateway ${it.code}: ${it.body?.string()?.take(200)}")
                val out = it.body?.bytes() ?: byteArrayOf()
                // Header transkrip = percent-encoded UTF-8 (lihat gateway/app/protocol.md);
                // membacanya mentah akan menampilkan "%E2%80%94" di jam.
                val transcriptIn = TokenStore.decodeTranscriptHeader(it.header("X-Transcript-In"))
                val transcriptOut = TokenStore.decodeTranscriptHeader(it.header("X-Transcript-Out"))
                WatchBridge.pushTranscript(ctx, transcriptOut.ifBlank { "(jawaban suara tanpa teks)" })
                Log.i(TAG, "askOnce ok: in='${transcriptIn.take(80)}' wav=${out.size}B")
                out to transcriptIn
            }
        } finally {
            // Jangan tinggalkan rekaman suara user di cache (aturan privasi di gateway/README.md).
            if (!recording.delete()) Log.w(TAG, "gagal hapus rekaman sementara: ${recording.name}")
        }
    }

    private suspend fun recordMic(ctx: Context, secs: Int): File = withContext(Dispatchers.IO) {
        val out = File(ctx.cacheDir, "tanya_${System.currentTimeMillis()}.m4a")
        val rec = if (Build.VERSION.SDK_INT >= 31) {
            MediaRecorder(ctx)
        } else {
            @Suppress("DEPRECATION")
            MediaRecorder()
        }
        rec.apply {
            setAudioSource(MediaRecorder.AudioSource.MIC)
            setOutputFormat(MediaRecorder.OutputFormat.MPEG_4)
            setAudioEncoder(MediaRecorder.AudioEncoder.AAC)
            setAudioSamplingRate(16_000)
            setAudioChannels(1)
            setOutputFile(out.absolutePath)
            prepare()
            start()
        }
        try {
            kotlinx.coroutines.delay(secs * 1000L)
        } finally {
            runCatching { rec.stop() }
            runCatching { rec.release() }
        }
        out
    }
}
