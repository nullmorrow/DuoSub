package app.duosub.tablet

import android.app.ActivityManager
import android.app.Application
import android.app.ApplicationExitInfo
import android.os.Build
import java.io.File
import java.nio.ByteBuffer
import java.nio.charset.CodingErrorAction
import java.time.Instant
import java.util.concurrent.Executors

class TabletApplication : Application() {
    lateinit var diagnostics: DiagnosticQueue
        private set
    private val delivery = Executors.newSingleThreadExecutor()

    override fun onCreate() {
        super.onCreate()
        diagnostics = DiagnosticQueue(File(filesDir, "tablet-diagnostics"))
        val previous = Thread.getDefaultUncaughtExceptionHandler()
        Thread.setDefaultUncaughtExceptionHandler { thread, error ->
            try {
                val created = Instant.now().toString()
                diagnostics.add(crashRecordText(version(), Build.MODEL, Build.VERSION.RELEASE, created, thread.name, error), created)
            } catch (_: Throwable) { /* Recording must never replace Android's crash handling. */ }
            finally { previous?.uncaughtException(thread, error) }
        }
        delivery.execute {
            try { collectExits() } catch (_: Exception) { /* Retry historical records next process start. */ }
            catch (_: OutOfMemoryError) { /* Do not turn diagnosis into another crash. */ }
        }
    }

    @Suppress("DEPRECATION")
    private fun version(): String = packageManager.getPackageInfo(packageName, 0).versionName.orEmpty()

    private fun collectExits() {
        val manager = getSystemService(ActivityManager::class.java)
        val reported = diagnostics.lastReportedExit()
        val reasons = setOf(ApplicationExitInfo.REASON_CRASH, ApplicationExitInfo.REASON_CRASH_NATIVE,
            ApplicationExitInfo.REASON_ANR, ApplicationExitInfo.REASON_LOW_MEMORY, ApplicationExitInfo.REASON_EXCESSIVE_RESOURCE_USAGE)
        for (exit in manager.getHistoricalProcessExitReasons(packageName, 0, 0).sortedBy { it.timestamp }) {
            if (exit.timestamp <= reported || exit.reason !in reasons) continue
            val created = Instant.ofEpochMilli(exit.timestamp).toString()
            val text = StringBuilder(exitRecordText(version(), Build.MODEL, Build.VERSION.RELEASE, created, exit.reason,
                exit.description.orEmpty(), exit.importance, exit.pss, exit.rss))
            // Native tombstones may be binary protobuf. Read bounded bytes and accept strict UTF-8 only.
            val trace = try {
                exit.traceInputStream?.use { input ->
                    val bytes = ByteArray(32768)
                    var count = 0
                    while (count < bytes.size) {
                        val read = input.read(bytes, count, bytes.size - count)
                        if (read <= 0) break
                        count += read
                    }
                    if ((0 until count).any { bytes[it] == 0.toByte() }) null else Charsets.UTF_8.newDecoder()
                        .onMalformedInput(CodingErrorAction.REPORT).decode(ByteBuffer.wrap(bytes, 0, count)).toString()
                }
            } catch (_: Exception) { null }
            // ANR exception messages and ancillary dumps may contain app data; keep stack locations only.
            trace?.lineSequence()?.filter { it.trimStart().startsWith("at ") || it.trimStart().startsWith("native: #") }
                ?.forEach { text.append(it).append('\n') }
            diagnostics.add(text.toString(), created, exit.timestamp, "exit-${exit.timestamp}-${exit.reason}")
        }
    }

    /** Delivery has its own executor so a slow log upload never holds playback or edit work. */
    fun deliverDiagnostics(client: TabletClient, delivered: () -> Unit) {
        delivery.execute {
            try {
                if (diagnostics.flush { body ->
                    client.open("/v1/diagnostics", "POST", body = body).use { check(it.status in 200..299) }
                } > 0) delivered()
            } catch (_: Exception) { /* Keep files; retry on the next successful connection. */ }
            catch (_: OutOfMemoryError) { /* Playback remains independent of diagnostics. */ }
        }
    }
}
