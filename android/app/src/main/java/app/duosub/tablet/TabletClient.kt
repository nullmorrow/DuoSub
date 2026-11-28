package app.duosub.tablet

import java.io.Closeable
import java.io.InputStream
import java.io.ByteArrayOutputStream
import java.net.HttpURLConnection
import java.net.InetAddress
import java.net.URI
import java.net.URLEncoder
import java.util.concurrent.ConcurrentHashMap
import java.util.zip.GZIPInputStream
import org.json.JSONObject

/** Resolves once at pairing and pins a numeric LAN address, including for media. */
data class PcAddress(val base: String) {
    companion object {
        fun parse(input: String): PcAddress {
            val uri = URI(if (input.contains("://")) input.trim() else "http://${input.trim()}")
            require(uri.scheme == "http" && uri.userInfo == null && uri.query == null && uri.fragment == null)
            require(uri.path.isNullOrEmpty() || uri.path == "/")
            val addresses = InetAddress.getAllByName(requireNotNull(uri.host))
            require(addresses.isNotEmpty() && addresses.all { isLan(it) })
            val host = addresses.first().hostAddress!!
            val port = if (uri.port == -1) 47321 else uri.port
            require(port in 1..65535)
            return PcAddress(URI("http", null, host, port, null, null, null).toASCIIString())
        }
        fun isLan(address: InetAddress): Boolean =
            !address.isLoopbackAddress && (address.isSiteLocalAddress || address.isLinkLocalAddress ||
                (address.address.size == 16 && address.address[0].toInt() and 0xfe == 0xfc))
    }
}

class HttpReply(private val connection: HttpURLConnection, private val finished: () -> Unit) : Closeable {
    val status: Int get() = connection.responseCode
    fun header(name: String): String? = connection.getHeaderField(name)
    fun input(): InputStream = connection.inputStream
    override fun close() { connection.disconnect(); finished() }
}

/** [message] is the Chinese text shown to the user; [code] and [serverMessage] come from the PC. */
class TabletHttpException(val status: Int, val code: String, val serverMessage: String) :
    java.io.IOException(TabletErrors.text(status, code, serverMessage)) {
    /** The PC is still building the preview or is briefly busy: retry quietly instead of alarming the user. */
    val transient: Boolean get() = code == "preview_pending" || code == "backend_timeout"
}

object TabletErrors {
    const val PREPARING = "电脑正在准备字幕…"
    fun text(status: Int, code: String, serverMessage: String): String = when (code) {
        "preview_pending" -> PREPARING
        "backend_timeout" -> "电脑正忙，稍后自动重试"
        "disabled" -> "电脑上的「平板连接」已关闭"
        "unauthorized" -> "配对已失效：请在电脑「工具 → 平板连接」里重新配对"
        "invalid_code" -> "配对码不对"
        "pairing_locked" -> "配对码输错太多次，请稍后再试"
        "video_unavailable" -> "电脑上找不到这一集的原视频，或预览视频还没生成好"
        "invalid_operation" -> when {
            serverMessage.startsWith("Open an episode") -> "请先在电脑上打开这一集"
            serverMessage.contains("episode job") -> "电脑上正在处理这一集，稍后再试"
            serverMessage.contains("preview video job") -> "电脑上正在生成预览视频，稍后再试"
            else -> "电脑上现在不能做这个操作"
        }
        "internal_error" -> "电脑端出错了：详情在电脑的运行日志里"
        else -> "电脑返回错误（$status）"
    }
}

class TabletClient(val address: PcAddress, private val token: String? = null) : Closeable {
    private val connections = ConcurrentHashMap.newKeySet<HttpURLConnection>()
    @Volatile private var closed = false

    fun open(path: String, method: String = "GET", headers: Map<String, String> = emptyMap(), body: JSONObject? = null,
        readTimeoutMs: Int = 15000): HttpReply {
        require(path.startsWith("/v1/") && !path.contains('#'))
        require(readTimeoutMs > 0)
        check(!closed)
        val connection = URI(address.base + path).toURL().openConnection() as HttpURLConnection
        connections.add(connection)
        try {
            check(!closed)
            connection.instanceFollowRedirects = false
            connection.connectTimeout = 8000
            connection.readTimeout = readTimeoutMs
            connection.requestMethod = method
            connection.setRequestProperty("Accept-Encoding", "identity")
            token?.let { connection.setRequestProperty("Authorization", "Bearer $it") }
            headers.forEach { (key, value) -> connection.setRequestProperty(key, value) }
            if (body != null) {
                val bytes = body.toString().toByteArray(Charsets.UTF_8)
                connection.doOutput = true
                connection.setRequestProperty("Content-Type", "application/json")
                connection.setFixedLengthStreamingMode(bytes.size)
                connection.outputStream.use { it.write(bytes) }
            }
            val reply = HttpReply(connection) { connections.remove(connection) }
            // Redirects are rejected before any second host can receive credentials.
            if (reply.status !in 200..299 && reply.status != 416) {
                val error = connection.errorStream?.let { decoded(it, connection.getHeaderField("Content-Encoding")) }
                    ?.use { readBounded(it, 65536).toString(Charsets.UTF_8) }
                val body = runCatching { JSONObject(error ?: "{}").getJSONObject("error") }.getOrNull()
                throw TabletHttpException(reply.status, body?.optString("code").orEmpty(), body?.optString("message").orEmpty())
            }
            return reply
        } catch (error: Throwable) {
            connection.disconnect(); connections.remove(connection)
            throw error
        }
    }

    fun json(path: String, body: JSONObject? = null, readTimeoutMs: Int = 15000): JSONObject =
        open(path, if (body == null) "GET" else "POST", headers = mapOf("Accept-Encoding" to "gzip"),
            body = body, readTimeoutMs = readTimeoutMs).use { reply ->
            decoded(reply.input(), reply.header("Content-Encoding")).use { input ->
                val bytes = readBounded(input, 32 * 1024 * 1024)
                JSONObject(bytes.toString(Charsets.UTF_8))
            }
        }

    fun state() = TabletProtocol.state(json("/v1/state"))
    fun episodes() = TabletProtocol.episodes(json("/v1/episodes"))
    fun openEpisode(id: String) = json("/v1/episodes/${component(id)}/open", JSONObject())
    fun generate(id: String) = json("/v1/episodes/${component(id)}/preview-video", JSONObject())
    fun subtitle(since: Long? = null, waitSeconds: Int = 0): SubtitleSnapshot {
        require(since == null || since >= 0)
        require(waitSeconds in 0..25)
        val query = since?.let { "?since=$it&wait=$waitSeconds" }.orEmpty()
        return TabletProtocol.subtitle(json("/v1/subtitle$query",
            readTimeoutMs = maxOf(15000, waitSeconds * 1000 + 8000)))
    }
    fun videoPath(id: String) = "/v1/episodes/${component(id)}/video"
    override fun close() { closed = true; connections.forEach { it.disconnect() }; connections.clear() }
    companion object { fun component(value: String): String = URLEncoder.encode(value, "UTF-8").replace("+", "%20") }
}

private fun decoded(input: InputStream, encoding: String?): InputStream =
    if (encoding?.trim().equals("gzip", true)) {
        try { GZIPInputStream(input) } catch (error: Exception) { input.close(); throw error }
    } else input

private fun readBounded(input: InputStream, limit: Int): ByteArray {
    val output = ByteArrayOutputStream()
    val buffer = ByteArray(65536)
    while (true) {
        check(!Thread.currentThread().isInterrupted)
        val count = input.read(buffer)
        if (count < 0) return output.toByteArray()
        require(output.size().toLong() + count <= limit)
        output.write(buffer, 0, count)
    }
}
