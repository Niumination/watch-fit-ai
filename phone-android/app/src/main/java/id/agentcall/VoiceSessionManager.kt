package id.agentcall

import android.content.Context
import android.os.Bundle
import android.telecom.DisconnectCause
import android.util.Log
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch
import okhttp3.*
import okio.ByteString
import okio.ByteString.Companion.toByteString
import org.json.JSONObject
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.concurrent.TimeUnit

/**
 * Menyatukan: Telecom connection <-> AudioRouter(SCO) <-> WebSocket ke gateway.
 *
 * Kontrak wire (lihat gateway/app/protocol.md):
 *   HP -> GW : binary frame = PCM16LE mono @ rate (8k/16k) — 20 ms per frame
 *              text frame   = {"t":"hello","agent":"opencode","rate":16000,"device":"..."}
 *                              {"t":"end"}  {"t":"mute","on":true}
 *   GW -> HP : binary frame = PCM16LE mono @ rate — diputar ke speaker jam
 *              text frame   = {"t":"partial","text":"..."}   (transkrip sementara)
 *                              {"t":"final","text":"..."}     (untuk ditampilkan/diteruskan ke jam)
 *                              {"t":"state","v":"thinking|speaking|listening"}
 *                              {"t":"error","msg":"..."}
 *
 * Catatan threading: semua pekerjaan berat (SCO, HTTP token, TLS) dijalankan di
 * Dispatchers.IO. Callback Telecom berjalan di main thread, jadi memanggil
 * TokenStore.accessToken()/WatchAudioRoute.open() langsung di sana akan
 * NetworkOnMainThreadException atau ANR sebelum sesi sempat dimulai.
 */
object VoiceSessionManager {

    private const val TAG = "AgentCall"

    private lateinit var appCtx: Context
    private val work = CoroutineScope(SupervisorJob() + Dispatchers.IO)

    @Volatile private var ws: WebSocket? = null
    @Volatile private var route: WatchAudioRoute? = null
    @Volatile private var io: AudioIo? = null
    @Volatile private var conn: AgentCallConnection? = null
    @Volatile private var muted = false

    private val http: OkHttpClient by lazy {
        OkHttpClient.Builder()
            .pingInterval(15, TimeUnit.SECONDS)
            .build()
    }

    fun init(ctx: Context) { appCtx = ctx.applicationContext }

    fun start(ctx: Context, connection: AgentCallConnection, extras: Bundle?) {
        conn = connection
        muted = false
        if (!::appCtx.isInitialized) appCtx = ctx.applicationContext
        val agent = extras?.getString("agent") ?: Config.defaultAgent
        val gateway = extras?.getString("gateway") ?: Config.gatewayUrl

        work.launch {
            val r = WatchAudioRoute(appCtx)
            if (!r.open()) {
                Log.e(TAG, "SCO tidak tersedia — jam tidak ter-pair sebagai Bluetooth calling")
                connection.setDisconnected(DisconnectCause(DisconnectCause.ERROR))
                return@launch
            }
            route = r
            val rate = r.sampleRate

            io = AudioIo(
                r,
                onFrame = { buf, n -> if (!muted) ws?.send(buf.toLittleEndian(n)) },
                onLevel = { level -> // indikator level untuk UI jam
                    if (level > 3000) ws?.send("""{"t":"voice","level":$level}""")
                }
            )

            // Blocking HTTP (8 s) — sekarang di thread IO, bukan main thread.
            val token = TokenStore.accessToken(appCtx)
            if (token.isBlank()) {
                Log.e(TAG, "token sesi kosong — cek device secret di app & DEVICE_TOKENS di gateway")
                releaseAudio()
                connection.setDisconnected(DisconnectCause(DisconnectCause.ERROR))
                return@launch
            }

            val deviceId = Config.deviceId(appCtx)
            ws = http.newWebSocket(
                Request.Builder()
                    .url(gateway)
                    .header("Authorization", "Bearer $token")
                    .build(),
                object : WebSocketListener() {
                    override fun onOpen(w: WebSocket, response: Response) {
                        w.send("""{"t":"hello","agent":"$agent","rate":$rate,"device":"$deviceId"}""")
                        io?.startOutput()
                        io?.startInput()
                        conn?.setActive()
                    }

                    override fun onMessage(w: WebSocket, text: String) = onControl(text)

                    override fun onMessage(w: WebSocket, bytes: ByteString) {
                        val shorts = shortsFrom(bytes.toByteArray())
                        io?.write(shorts, shorts.size)
                    }

                    override fun onFailure(w: WebSocket, t: Throwable, r: Response?) {
                        Log.e(TAG, "WS failure: ${t.message}", t)
                        hangUp()
                    }
                }
            )
        }
    }

    fun answer() { /* audio sudah jalan saat onOpen; hook untuk mode incoming */ }

    fun setMuted(m: Boolean) {
        muted = m
        ws?.send("""{"t":"mute","on":$m}""")
    }

    /** Idempotent: aman dipanggil dari onFailure, onDisconnect, dan onReject. */
    fun hangUp() {
        runCatching { ws?.send("""{"t":"end"}"""); ws?.close(1000, "bye") }
        releaseAudio()
        ws = null
        conn = null            // jangan pegang Connection/Telecom service setelah sesi selesai
        muted = false
    }

    private fun releaseAudio() {
        io?.stop()
        route?.close()
        io = null
        route = null
    }

    private fun onControl(text: String) {
        val o = runCatching { JSONObject(text) }.getOrNull() ?: return
        when (o.optString("t")) {
            "final" -> WatchBridge.pushTranscript(appCtx, o.optString("text"))
            "state" -> WatchBridge.pushState(appCtx, o.optString("v"))
            "error" -> Log.w(TAG, "gateway: ${o.optString("msg")}")
        }
    }

    private fun ShortArray.toLittleEndian(n: Int): ByteString {
        val bb = ByteBuffer.allocate(n * 2).order(ByteOrder.LITTLE_ENDIAN)
        for (i in 0 until n) bb.putShort(this[i])
        return bb.array().toByteString()
    }

    private fun shortsFrom(b: ByteArray): ShortArray {
        val bb = ByteBuffer.wrap(b).order(ByteOrder.LITTLE_ENDIAN)
        val out = ShortArray(b.size / 2)
        for (i in out.indices) out[i] = bb.short
        return out
    }
}

/** Tempat mendaftarkan PhoneAccount self-managed, dipanggil sekali di Application.onCreate atau MainActivity. */
object AgentCallApp {
    fun registerPhoneAccount(ctx: Context) {
        val telecom = ctx.getSystemService(Context.TELECOM_SERVICE) as? android.telecom.TelecomManager ?: return
        val handle = phoneAccountHandle(ctx)
        val account = android.telecom.PhoneAccount.builder(handle, "AI Agent (AgentCall)")
            .setCapabilities(android.telecom.PhoneAccount.CAPABILITY_SELF_MANAGED)
            .setSupportedUriSchemes(listOf("tel"))
            .setShortDescription("Sesi suara dengan AI agent")
            .build()
        runCatching { telecom.registerPhoneAccount(account) }
    }
}
