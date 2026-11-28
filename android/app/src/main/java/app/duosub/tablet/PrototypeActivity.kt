package app.duosub.tablet

import android.app.Activity
import android.app.AlertDialog
import android.content.Intent
import android.graphics.Color
import android.media.MediaCodecList
import android.net.Uri
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.provider.DocumentsContract
import android.view.Gravity
import android.view.SurfaceView
import android.view.View
import android.view.WindowManager
import android.widget.*
import androidx.media3.common.MediaItem
import androidx.media3.common.Player
import androidx.media3.common.VideoSize
import androidx.media3.common.util.UnstableApi
import androidx.media3.exoplayer.ExoPlayer
import androidx.media3.exoplayer.analytics.AnalyticsListener
import java.io.File
import java.io.ByteArrayOutputStream
import java.util.UUID
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.math.roundToInt

@UnstableApi
class PrototypeActivity : Activity() {
    private lateinit var player: ExoPlayer
    private lateinit var surface: SurfaceView
    private lateinit var overlay: SubtitleOverlayView
    private lateinit var sync: FrameSubtitleSync
    private lateinit var stage: FrameLayout
    private lateinit var stats: TextView
    private lateinit var status: TextView
    private lateinit var seek: SeekBar
    private val main = Handler(Looper.getMainLooper())
    private val io = Executors.newSingleThreadExecutor()
    private val preferences by lazy { getSharedPreferences("stage0", MODE_PRIVATE) }
    private var videoSize = VideoSize(1920, 1080)
    private var decoder = "not initialized"
    private var destroyed = false
    private var scrubbing = false
    private var benchmarkCancel: AtomicBoolean? = null
    private var benchmarkDialog: AlertDialog? = null

    override fun onCreate(state: Bundle?) {
        super.onCreate(state)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        window.decorView.windowInsetsController?.hide(android.view.WindowInsets.Type.systemBars())
        val root = FrameLayout(this).apply { setBackgroundColor(Color.BLACK) }
        stage = FrameLayout(this)
        surface = SurfaceView(this)
        overlay = SubtitleOverlayView(this)
        stage.addView(surface)
        stage.addView(overlay)
        root.addView(stage, FrameLayout.LayoutParams(-1, -1))
        val tools = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }
        fun button(label: String, action: () -> Unit) {
            tools.addView(Button(this).apply { text = label; setOnClickListener { action() } })
        }
        button("Video") { pick(VIDEO) }
        button("ASS") { pick(ASS) }
        button("Fonts folder") { pick(FONTS) }
        button("Run benchmark") { benchmarkRanges() }
        status = TextView(this).apply { setTextColor(Color.WHITE); text = "Stage 0 · Pick video, ASS and fonts" }
        tools.addView(status)
        root.addView(tools, FrameLayout.LayoutParams(-1, -2, Gravity.TOP))
        stats = TextView(this).apply {
            setTextColor(Color.GREEN); setBackgroundColor(0xA0000000.toInt()); textSize = 14f
        }
        root.addView(stats, FrameLayout.LayoutParams(-1, -2, Gravity.BOTTOM).apply { bottomMargin = 52 })
        seek = SeekBar(this).apply { max = 10000 }
        root.addView(seek, FrameLayout.LayoutParams(-1, 52, Gravity.BOTTOM))
        setContentView(root)
        sync = FrameSubtitleSync(overlay) { message -> main.post { showError(message) } }
        player = ExoPlayer.Builder(this).build()
        player.setVideoSurfaceView(surface)
        player.setVideoFrameMetadataListener(sync)
        player.addListener(object : Player.Listener {
            override fun onVideoSizeChanged(size: VideoSize) { videoSize = size; layoutVideo() }
            override fun onPositionDiscontinuity(old: Player.PositionInfo, new: Player.PositionInfo, reason: Int) {
                sync.seek(new.positionMs)
            }
            override fun onPlayerError(error: androidx.media3.common.PlaybackException) {
                showError(error.message ?: error.errorCodeName)
            }
        })
        player.addAnalyticsListener(object : AnalyticsListener {
            override fun onVideoDecoderInitialized(eventTime: AnalyticsListener.EventTime, decoderName: String,
                initializedTimestampMs: Long, initializationDurationMs: Long) {
                val info = MediaCodecList(MediaCodecList.ALL_CODECS).codecInfos.firstOrNull { it.name == decoderName }
                decoder = "$decoderName · hardware=${info?.isHardwareAccelerated ?: "unknown"}"
            }
        })
        overlay.setOnClickListener { if (player.isPlaying) player.pause() else player.play() }
        overlay.setOnLongClickListener {
            stats.visibility = if (stats.visibility == View.VISIBLE) View.GONE else View.VISIBLE
            true
        }
        seek.setOnSeekBarChangeListener(object : SeekBar.OnSeekBarChangeListener {
            override fun onStartTrackingTouch(bar: SeekBar) { scrubbing = true }
            override fun onStopTrackingTouch(bar: SeekBar) {
                if (player.duration > 0) player.seekTo(player.duration * bar.progress / bar.max)
                scrubbing = false
            }
            override fun onProgressChanged(bar: SeekBar, progress: Int, fromUser: Boolean) {}
        })
        stage.addOnLayoutChangeListener { _, _, _, _, _, _, _, _, _ -> layoutVideo() }
        preferences.getString("video", null)?.let { openVideo(Uri.parse(it), false) }
        preferences.getString("ass", null)?.let { loadAss(Uri.parse(it)) }
        preferences.getString("fonts", null)?.let { sync.load(null, File(it)) }
        main.post(tick)
    }

    private fun layoutVideo() {
        val rect = letterbox(stage.width, stage.height, videoSize.width, videoSize.height, videoSize.pixelWidthHeightRatio)
        if (rect.width <= 0 || rect.height <= 0) return
        val w = rect.width.roundToInt()
        val h = rect.height.roundToInt()
        for (view in listOf(surface, overlay)) {
            val current = view.layoutParams as FrameLayout.LayoutParams
            if (current.width != w || current.height != h || current.leftMargin != rect.left.roundToInt() || current.topMargin != rect.top.roundToInt()) {
                view.layoutParams = FrameLayout.LayoutParams(w, h).apply {
                    leftMargin = rect.left.roundToInt(); topMargin = rect.top.roundToInt()
                }
            }
        }
        // Layout notifications can repeat without changing geometry.
        val key = "$w,$h,${videoSize.width},${videoSize.height},${videoSize.pixelWidthHeightRatio}"
        if (overlay.tag != key) {
            overlay.tag = key
            sync.configure(w, h, videoSize.width, videoSize.height, videoSize.pixelWidthHeightRatio)
            sync.request(player.currentPosition)
        }
    }

    private val tick = object : Runnable {
        override fun run() {
            if (destroyed) return
            if (!player.isPlaying && benchmarkCancel == null) sync.request(player.currentPosition)
            if (!scrubbing && player.duration > 0) seek.progress = (player.currentPosition * seek.max / player.duration).toInt()
            val now = SystemClock.elapsedRealtime()
            val s = sync.stats.summary(now)
            val fps = sync.frames.summary(now).count / 5.0
            val counters = player.videoDecoderCounters
            counters?.ensureUpdated()
            stats.text = "%.1f render fps · libass avg %.2f / p95 %.2f / max %.2f ms (5 s)\nvideo rendered %d · dropped %d · %s".format(
                fps, s.average, s.p95, s.maximum, counters?.renderedOutputBufferCount ?: 0,
                counters?.droppedBufferCount ?: 0, decoder)
            main.postDelayed(this, 250)
        }
    }

    private fun pick(request: Int) {
        val intent = if (request == FONTS) Intent(Intent.ACTION_OPEN_DOCUMENT_TREE) else
            Intent(Intent.ACTION_OPEN_DOCUMENT).apply { addCategory(Intent.CATEGORY_OPENABLE); type = if (request == VIDEO) "video/*" else "*/*" }
        intent.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_PERSISTABLE_URI_PERMISSION)
        startActivityForResult(intent, request)
    }

    @Deprecated("Prototype SAF entry point")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        if (resultCode != RESULT_OK) return
        val uri = data?.data ?: return
        try {
            require(data.flags and Intent.FLAG_GRANT_READ_URI_PERMISSION != 0) { "Picker did not grant read access" }
            contentResolver.takePersistableUriPermission(uri, Intent.FLAG_GRANT_READ_URI_PERMISSION)
            when (requestCode) {
                VIDEO -> { preferences.edit().putString("video", uri.toString()).apply(); openVideo(uri, true) }
                ASS -> loadAss(uri)
                FONTS -> copyFonts(uri)
            }
        } catch (error: Exception) { showError(error.message ?: "Cannot open selection") }
    }

    private fun openVideo(uri: Uri, play: Boolean) {
        player.setMediaItem(MediaItem.fromUri(uri))
        player.prepare()
        player.playWhenReady = play
    }

    private fun loadAss(uri: Uri) {
        status.text = "Loading ASS…"
        io.execute {
            try {
                val bytes = contentResolver.openInputStream(uri)?.use { input ->
                    val output = ByteArrayOutputStream()
                    val buffer = ByteArray(65536)
                    while (true) {
                        check(!Thread.currentThread().isInterrupted) { "ASS load cancelled" }
                        val read = input.read(buffer)
                        if (read < 0) break
                        require(output.size() + read <= 16 * 1024 * 1024) { "ASS exceeds 16 MiB" }
                        output.write(buffer, 0, read)
                    }
                    output.toByteArray()
                } ?: error("Cannot read ASS")
                sync.load(bytes, null as List<File>?)
                preferences.edit().putString("ass", uri.toString()).apply()
                main.post { if (!destroyed) { status.text = "ASS loaded"; sync.request(player.currentPosition) } }
            } catch (error: Exception) { main.post { showError(error.message ?: "ASS load failed") } }
        }
    }

    private fun copyFonts(tree: Uri) {
        status.text = "Copying fonts…"
        io.execute {
            try {
                val directory = File(filesDir, "fonts-${UUID.randomUUID()}").apply { check(mkdirs()) }
                var total = 0L
                var count = 0
                fun visit(id: String, depth: Int) {
                    require(depth < 16) { "Font folder nesting exceeds 16 levels" }
                    val children = DocumentsContract.buildChildDocumentsUriUsingTree(tree, id)
                    val columns = arrayOf(DocumentsContract.Document.COLUMN_DOCUMENT_ID,
                        DocumentsContract.Document.COLUMN_MIME_TYPE, DocumentsContract.Document.COLUMN_DISPLAY_NAME)
                    contentResolver.query(children, columns, null, null, null)?.use { cursor ->
                        while (cursor.moveToNext()) {
                            check(!Thread.currentThread().isInterrupted) { "Copy cancelled" }
                            val childId = cursor.getString(0)
                            if (cursor.getString(1) == DocumentsContract.Document.MIME_TYPE_DIR) visit(childId, depth + 1)
                            else {
                                val name = cursor.getString(2) ?: ""
                                val extension = name.substringAfterLast('.', "").lowercase()
                                if (extension !in setOf("ttf", "otf", "ttc", "otc")) continue
                                val child = DocumentsContract.buildDocumentUriUsingTree(tree, childId)
                                val output = File(directory, "${count++}.$extension")
                                contentResolver.openInputStream(child)?.use { input ->
                                    output.outputStream().use { destination ->
                                        val buffer = ByteArray(65536)
                                        var size = 0L
                                        while (true) {
                                            check(!Thread.currentThread().isInterrupted) { "Copy cancelled" }
                                            val read = input.read(buffer)
                                            if (read < 0) break
                                            size += read; total += read
                                            require(size <= 64L * 1024 * 1024 && total <= 512L * 1024 * 1024) { "Fonts exceed 64 MiB/file or 512 MiB/folder" }
                                            destination.write(buffer, 0, read)
                                        }
                                    }
                                } ?: error("Cannot read font $name")
                            }
                        }
                    } ?: error("Cannot list fonts folder")
                }
                visit(DocumentsContract.getTreeDocumentId(tree), 0)
                require(count > 0) { "No TTF/OTF/TTC/OTC fonts found" }
                preferences.edit().putString("fonts", directory.absolutePath).apply()
                sync.load(null, directory)
                main.post { if (!destroyed) { status.text = "$count fonts copied"; sync.request(player.currentPosition) } }
            } catch (error: Exception) { main.post { showError(error.message ?: "Font copy failed") } }
        }
    }

    private fun benchmarkRanges() {
        val input = EditText(this).apply { hint = "Seconds, e.g. 60-70,120-130"; setText("0-10") }
        AlertDialog.Builder(this).setTitle("Benchmark ranges (seconds)").setView(input)
            .setNegativeButton("Cancel", null).setPositiveButton("Run") { _, _ ->
                try {
                    val ranges = input.text.toString().split(',').map { text ->
                        val pair = text.trim().split('-')
                        require(pair.size == 2) { "Use start-end seconds" }
                        BenchmarkRange((pair[0].toDouble() * 1000).toLong(), (pair[1].toDouble() * 1000).toLong())
                    }
                    player.pause()
                    val cancel = AtomicBoolean(false)
                    benchmarkCancel = cancel
                    benchmarkDialog = AlertDialog.Builder(this).setTitle("Offscreen benchmark")
                        .setMessage("1920x1080, every 1/24 s. Playback paused.")
                        .setNegativeButton("Cancel") { _, _ -> cancel.set(true) }
                        .setOnCancelListener { cancel.set(true) }.show()
                    sync.benchmark(ranges, cancel) { report -> main.post {
                        benchmarkCancel = null
                        benchmarkDialog?.dismiss(); benchmarkDialog = null
                        if (!destroyed) AlertDialog.Builder(this).setTitle("Benchmark result").setMessage(report).setPositiveButton("OK", null).show()
                    } }
                } catch (error: Exception) { showError(error.message ?: "Invalid ranges") }
            }.show()
    }

    private fun showError(message: String) {
        benchmarkCancel?.set(true); benchmarkCancel = null
        benchmarkDialog?.dismiss(); benchmarkDialog = null
        if (!destroyed) { status.text = message; Toast.makeText(this, message, Toast.LENGTH_LONG).show() }
    }
    override fun onStop() { player.pause(); super.onStop() }
    override fun onDestroy() {
        destroyed = true
        main.removeCallbacksAndMessages(null)
        benchmarkCancel?.set(true); benchmarkDialog?.dismiss()
        player.clearVideoFrameMetadataListener(sync)
        player.release()
        io.shutdownNow()
        sync.close()
        super.onDestroy()
    }
    companion object { private const val VIDEO = 1; private const val ASS = 2; private const val FONTS = 3 }
}
