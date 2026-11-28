package app.duosub.tablet

import android.graphics.Bitmap
import android.os.Handler
import android.os.HandlerThread
import android.os.SystemClock
import androidx.media3.common.Format
import androidx.media3.exoplayer.video.VideoFrameMetadataListener
import android.media.MediaFormat
import java.io.File
import java.util.concurrent.atomic.AtomicBoolean

/** Frame metadata is the clock during playback. UI position is used only at rest. */
@androidx.media3.common.util.UnstableApi
class FrameSubtitleSync(private val overlay: SubtitleOverlayView, private val onError: (String) -> Unit) :
    VideoFrameMetadataListener {
    private val thread = HandlerThread("DuoSub subtitles").apply { start() }
    private val handler = Handler(thread.looper)
    private val closed = AtomicBoolean(false)
    @Volatile var frozen = false
    private var renderer: SubtitleRenderer? = null
    @Volatile private var memoryRetry = false
    private var back: Bitmap? = null
    private var width = 0
    private var height = 0
    private var videoWidth = 1920
    private var videoHeight = 1080
    private var aspect = 1.0
    private var ass: ByteArray? = null
    private var fonts: List<File>? = null
    private data class Frame(val timeMs: Long, val releaseNs: Long)
    private val requestLock = Any()
    private var latest: Frame? = null
    private var busy = false
    private var generation = 0
    private var revision: Long? = null
    private var lastTimeMs = 0L
    val stats = StatsWindow()
    val frames = StatsWindow()

    private fun safely(action: () -> Unit) {
        try { action() }
        catch (_: OutOfMemoryError) {
            renderer?.close(); renderer = null
            back = null; overlay.clear(); generation++
            memoryRetry = true
            onError(SUBTITLE_MEMORY_ERROR)
        } catch (error: Exception) { onError(error.message ?: error.javaClass.simpleName) }
    }
    fun configure(w: Int, h: Int, vw: Int, vh: Int, pixelAspect: Float) {
        handler.post {
            if (closed.get()) return@post
            width = w; height = h; videoWidth = vw; videoHeight = vh; aspect = pixelAspect.toDouble()
            back = null
            generation++
            renderer?.invalidate()
            overlay.clear()
        }
    }
    fun load(bytes: ByteArray?, directory: File?) =
        load(bytes, directory?.walkTopDown()?.filter { it.isFile }?.toList())

    fun load(bytes: ByteArray?, files: List<File>?, revision: Long? = null) {
        handler.post {
            if (closed.get()) return@post
            safely {
                val nextAss = bytes ?: ass
                val nextFonts = files ?: fonts
                // Keep the desired snapshot so a later unchanged poll can retry after OOM.
                val reuse = reuseSubtitleRenderer(renderer != null, fonts, nextFonts)
                ass = nextAss; fonts = nextFonts
                if (reuse) {
                    nextAss?.let { renderer!!.loadAss(it) }
                } else {
                    val previous = renderer
                    renderer = null
                    back = null; overlay.clear()
                    renderer = replaceFontRenderer(previous, { SubtitleRenderer() }) { replacement ->
                        nextFonts?.let { replacement.loadFonts(it) }
                        nextAss?.let { replacement.loadAss(it) }
                    }
                }
                ass = nextAss
                fonts = nextFonts
                memoryRetry = false
                this.revision = revision ?: this.revision
                generation++
                // Loading a track invalidates libass even when playback is paused.
                val timeMs = synchronized(requestLock) { latest?.timeMs ?: lastTimeMs }
                request(timeMs)
            }
        }
    }
    fun retryIfNeeded() {
        if (memoryRetry) load(null, null as List<File>?)
    }
    fun seek(timeMs: Long) {
        handler.post {
            if (closed.get()) return@post
            generation++
            renderer?.invalidate()
            request(timeMs)
        }
    }
    override fun onVideoFrameAboutToBeRendered(presentationTimeUs: Long, releaseTimeNs: Long,
        format: Format, mediaFormat: MediaFormat?) {
        request(timestampToMs(presentationTimeUs), releaseTimeNs)
    }
    fun request(timeMs: Long, releaseNs: Long = System.nanoTime()) {
        if (closed.get() || frozen) return
        synchronized(requestLock) {
            latest = Frame(timeMs, releaseNs)
            if (!busy) { busy = true; handler.post { drain() } }
        }
    }
    private fun drain() {
        val frame = synchronized(requestLock) { val value = latest; latest = null; value }
        if (closed.get() || frame == null) { synchronized(requestLock) { busy = false }; return }
        lastTimeMs = frame.timeMs
        var changed = false
        val token = generation
        safely {
            if (width > 0 && height > 0 && renderer != null) {
                val bitmap = back?.takeIf { it.width == width && it.height == height }
                    ?: Bitmap.createBitmap(width, height, Bitmap.Config.ARGB_8888).also { back = it }
                val start = System.nanoTime()
                changed = renderer!!.render(bitmap, frame.timeMs, videoWidth, videoHeight, aspect)
                stats.add(SystemClock.elapsedRealtime(), (System.nanoTime() - start) / 1e6)
                frames.add(SystemClock.elapsedRealtime(), 0.0)
            }
        }
        val delayMs = ((frame.releaseNs - System.nanoTime()) / 1_000_000).coerceAtLeast(0)
        handler.postDelayed({
            if (!closed.get() && !frozen && changed && token == generation) back?.let { back = overlay.publish(it, renderer!!.publishedDamage(), revision) }
            val again = synchronized(requestLock) {
                if (latest == null) { busy = false; false } else true
            }
            if (again) drain()
        }, delayMs)
    }
    fun benchmark(ranges: List<BenchmarkRange>, cancelled: AtomicBoolean, result: (String) -> Unit) {
        handler.post {
            safely {
                val benchmark = SubtitleRenderer()
                try {
                    fonts?.let { benchmark.loadFonts(it) }
                    benchmark.loadAss(requireNotNull(ass) { "Pick an ASS file first" })
                    val bitmap = Bitmap.createBitmap(1920, 1080, Bitmap.Config.ARGB_8888)
                    val samples = ArrayList<Double>()
                    try {
                        for (range in ranges) {
                            var frame = 0L
                            while (range.timestampMs(frame) < range.endMs && !cancelled.get() && !closed.get()) {
                                val start = System.nanoTime()
                                benchmark.render(bitmap, range.timestampMs(frame++), videoWidth, videoHeight, aspect)
                                samples.add((System.nanoTime() - start) / 1e6)
                            }
                        }
                        val s = summarize(samples)
                        result("${if (cancelled.get()) "Cancelled. " else ""}${s.count} frames, 1920x1080 / 24 fps\navg %.2f / p95 %.2f / max %.2f ms".format(s.average, s.p95, s.maximum))
                    } finally { bitmap.recycle() }
                } finally { benchmark.close() }
            }
        }
    }
    fun close() {
        if (!closed.compareAndSet(false, true)) return
        handler.post {
            renderer?.close(); renderer = null
            overlay.clear(); back = null
            handler.removeCallbacksAndMessages(null)
            thread.quitSafely()
        }
    }
}
