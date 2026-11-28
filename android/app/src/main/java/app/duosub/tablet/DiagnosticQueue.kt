package app.duosub.tablet

import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.time.Instant
import java.util.UUID

const val DIAGNOSTICS_DELIVERED = "上次异常退出的记录已交给电脑"
const val SUBTITLE_MEMORY_ERROR = "平板内存不足，字幕暂时无法显示"

/**
 * Class, message and frames. The message is kept (one line, at most 300 characters): the record only goes to
 * the user's own paired PC, and without it most failures (a failed check, a JSON field, an allocation size)
 * cannot be told apart.
 */
fun crashRecordText(version: String, model: String, android: String, created: String,
    thread: String, error: Throwable): String {
    val out = StringBuilder("App: $version\nDevice: $model\nAndroid: $android\nTime: $created\nThread: $thread\n")
    var cause: Throwable? = error
    repeat(8) {
        val current = cause ?: return@repeat
        out.append(current.javaClass.name)
        current.message?.replace(Regex("\\s+"), " ")?.take(300)?.takeIf { it.isNotBlank() }?.let { out.append(": ").append(it) }
        out.append('\n')
        current.stackTrace.take(64).forEach { out.append("  at ").append(it).append('\n') }
        cause = current.cause?.takeUnless { it === current }
    }
    return diagnosticText(out.toString())
}

/** android.app.ApplicationExitInfo reason codes that are recorded, by the name of their constant. */
fun exitReasonName(reason: Int): String = when (reason) {
    3 -> "LOW_MEMORY"
    4 -> "CRASH"
    5 -> "CRASH_NATIVE"
    6 -> "ANR"
    9 -> "EXCESSIVE_RESOURCE_USAGE"
    else -> "OTHER"
}

/**
 * An exit Android remembers from an earlier run. The system keeps no version with it, so the version line names
 * the app that reports it; a visible app has importance 100, one killed in the background 400.
 */
fun exitRecordText(reportedBy: String, model: String, android: String, created: String, reason: Int,
    description: String, importance: Int, pss: Long, rss: Long): String =
    "Reported by app: $reportedBy (the exit may be from an earlier version)\nDevice: $model\nAndroid: $android\n" +
        "Time: $created\nReason: $reason ${exitReasonName(reason)}\nDescription: $description\n" +
        "Importance: $importance\nPSS: $pss\nRSS: $rss\n"

/** Keep each record below 32 KiB without splitting a UTF-8 character. */
fun diagnosticText(text: String): String {
    val bytes = text.toByteArray(Charsets.UTF_8)
    if (bytes.size <= 32768) return text
    var end = 32768
    while (bytes[end].toInt() and 0xc0 == 0x80) end--
    return bytes.copyOf(end).toString(Charsets.UTF_8)
}

data class DiagnosticRecord(val id: String, val created: String, val text: String, val exitTimestamp: Long = 0) {
    fun json() = JSONObject().put("kind", "crash").put("created", created).put("text", text)
}

/** Private per-record atomic files survive crashes. Only an acknowledged batch is removed. */
class DiagnosticQueue(private val root: File, private val replace: (File, File) -> Unit = { source, target ->
    Files.move(source.toPath(), target.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
}) {
    fun add(text: String, created: String = Instant.now().toString(), exitTimestamp: Long = 0, id: String = UUID.randomUUID().toString()) =
        synchronized(lock) {
            require(Regex("[A-Za-z0-9-]+").matches(id))
            val target = File(root, "$id.json")
            if (!target.exists()) atomic(target, JSONObject().put("created", created).put("text", diagnosticText(text))
                .put("exitTimestamp", exitTimestamp).toString())
        }

    fun pending(): List<DiagnosticRecord> = synchronized(lock) {
        root.listFiles()?.filter { it.extension == "json" }?.sortedBy { it.name }?.map { file ->
            val json = JSONObject(file.readText(Charsets.UTF_8))
            DiagnosticRecord(file.nameWithoutExtension, json.getString("created"), json.getString("text"), json.optLong("exitTimestamp"))
        }.orEmpty()
    }

    fun lastReportedExit(): Long = synchronized(lock) {
        File(root, "reported-exit").takeIf { it.exists() }?.readText(Charsets.UTF_8)?.toLong() ?: 0
    }

    fun flush(send: (JSONObject) -> Unit): Int = synchronized(deliveryLock) {
        var delivered = 0
        for (batch in pending().chunked(8)) {
            send(JSONObject().put("records", JSONArray(batch.map { it.json() })))
            synchronized(lock) {
                val timestamp = maxOf(lastReportedExit(), batch.maxOf { it.exitTimestamp })
                // Persist acknowledgement before deletion; failed writes retain pending records.
                if (timestamp > 0) atomic(File(root, "reported-exit"), timestamp.toString())
                for (record in batch) {
                    check(File(root, record.id + ".json").delete())
                    delivered++
                }
            }
        }
        delivered
    }

    private fun atomic(file: File, text: String) {
        check(root.isDirectory || root.mkdirs())
        val part = File(root, file.name + ".part")
        FileOutputStream(part).use { it.write(text.toByteArray(Charsets.UTF_8)); it.fd.sync() }
        replace(part, file)
    }

    companion object {
        private val lock = Any()
        private val deliveryLock = Any()
    }
}
