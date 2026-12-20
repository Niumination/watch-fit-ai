package id.agentcall

import android.content.Context
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLDecoder
import java.net.URLEncoder
import org.json.JSONObject

/**
 * Token sesi pendek (15 menit) dari gateway: GET /rtc/token?device=..&token=<device_secret>
 *
 * Untuk SPIKE, device_secret boleh disimpan di SharedPreferences (isi manual).
 * Produksi: simpan di EncryptedSharedPreferences / Keystore, dan sediakan refresh.
 *
 * ⚠️ [accessToken] melakukan HTTP **blocking** (timeout 8 s). Jangan pernah memanggilnya
 * dari main thread: callback Telecom (`onCreateOutgoingConnection`) berjalan di main
 * thread, dan di sana panggilan ini melempar NetworkOnMainThreadException / memicu ANR.
 */
object TokenStore {

    private fun prefs(ctx: Context) = ctx.getSharedPreferences("agentcall", Context.MODE_PRIVATE)

    fun setDeviceSecret(ctx: Context, secret: String) =
        prefs(ctx).edit().putString("device_secret", secret).apply()

    fun getDeviceSecret(ctx: Context): String =
        prefs(ctx).getString("device_secret", "") ?: ""

    @Volatile private var cached: String? = null
    @Volatile private var expiresAt: Long = 0

    /** Ambil session token. **Blocking** — panggil dari Dispatchers.IO / thread background. */
    fun accessToken(ctx: Context): String {
        val now = System.currentTimeMillis() / 1000
        cached?.let { if (now < expiresAt - 60) return it }

        val secret = prefs(ctx).getString("device_secret", "") ?: ""
        val device = Config.deviceId(ctx)
        val base = Config.gatewayUrl
            .replace("wss://", "https://")
            .replace("/ws", "")
        val url = URL("$base/rtc/token?device=${enc(device)}&token=${enc(secret)}")
        val conn = (url.openConnection() as HttpURLConnection).apply {
            requestMethod = "GET"
            connectTimeout = 8000
            readTimeout = 8000
        }
        return try {
            conn.inputStream.bufferedReader().use { it.readText() }.let { body ->
                val o = JSONObject(body)
                val tok = o.getString("token")
                cached = tok
                expiresAt = now + o.optInt("ttl", 900)
                tok
            }
        } catch (e: Exception) {
            // Jangan crash: biarkan koneksi gagal dan tampilkan di log.
            ""
        } finally {
            conn.disconnect()
        }
    }

    /**
     * Header transkrip Jalur A dikirim gateway sebagai **percent-encoded UTF-8**
     * (header HTTP wajib latin-1; em dash/emoji akan membuat gateway 500 kalau mentah).
     * Lihat gateway/app/protocol.md.
     */
    fun decodeTranscriptHeader(value: String?): String {
        if (value.isNullOrEmpty()) return ""
        return try {
            URLDecoder.decode(value, "UTF-8")
        } catch (e: Exception) {
            value
        }
    }

    private fun enc(v: String): String = URLEncoder.encode(v, "UTF-8")

    fun clear() {
        cached = null
        expiresAt = 0
    }
}
