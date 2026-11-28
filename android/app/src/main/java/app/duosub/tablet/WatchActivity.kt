package app.duosub.tablet

import android.app.Activity
import android.app.AlertDialog
import android.graphics.Color
import android.net.Uri
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.view.*
import android.view.inputmethod.BaseInputConnection
import android.view.inputmethod.InputMethodManager
import android.widget.*
import androidx.media3.common.C
import androidx.media3.common.MediaItem
import androidx.media3.common.Player
import androidx.media3.common.VideoSize
import androidx.media3.common.util.UnstableApi
import androidx.media3.datasource.BaseDataSource
import androidx.media3.datasource.DataSource
import androidx.media3.datasource.DataSpec
import androidx.media3.exoplayer.ExoPlayer
import androidx.media3.exoplayer.source.DefaultMediaSourceFactory
import org.json.JSONObject
import java.io.File
import java.io.InputStream
import java.util.concurrent.Executors
import kotlin.math.roundToInt

private const val DISCONNECTED = "电脑连接断开：现在只能记 Memo"

/** All edits stay on the paired PC; Memo is durable before any network request. */
@UnstableApi
class WatchActivity : Activity() {
    private lateinit var player: ExoPlayer
    private lateinit var sync: FrameSubtitleSync
    private lateinit var stage: FrameLayout
    private lateinit var surface: SurfaceView
    private lateinit var overlay: SubtitleOverlayView
    private lateinit var selection: SelectionView
    @Volatile private lateinit var client: TabletClient
    private lateinit var controls: LinearLayout
    private lateinit var operations: LinearLayout
    private lateinit var controlPanel: LinearLayout
    private lateinit var operationPanel: LinearLayout
    private lateinit var caption: TextView
    private lateinit var seek: SeekBar
    private lateinit var banner: TextView
    private lateinit var memoQueue: MemoQueue
    @Volatile private var connected = true
    private val positionWriter = Executors.newSingleThreadExecutor()
    private var positionSettings: TabletSettings? = null
    private var positionKey: String? = null
    private var savedPosition = 0L
    private var resumeApplied = false
    private var lastPositionSave = 0L
    private var streaming = true
    private var nextReconnect = 0L
    private var memoOpen = false
    private var lastShownText = ""
    private lateinit var expectedProject: String
    private lateinit var expectedEpisode: String
    private lateinit var videoUri: Uri
    private val main = Handler(Looper.getMainLooper())
    private val io = Executors.newSingleThreadExecutor()
    private var videoSize = VideoSize(1920, 1080)
    @Volatile private var destroyed = false
    @Volatile private var active = false
    private var working = false
    private var polling = false
    private var dragging = false
    private var snapshot: SubtitleSnapshot? = null
    private var geometry: GeometryStore? = null
    private val prefetch = Executors.newSingleThreadExecutor()
    private var prefetchBusy = false
    private var prefetchCurrent = false
    private var nextPrefetchTry = 0L
    private var longPoll: Thread? = null
    private var ready = false
    private var skipSeconds = 5
    private var groupKey: Pair<Long?, String>? = null
    private var editAfterGroup = false
    private val barButtons = mutableListOf<Pair<Button, () -> Boolean>>()
    private var previousGroup: String? = null
    private var nextGroup: String? = null
    private lateinit var restoreButton: Button
    private var group: WatchGroup? = null
    private var selected: String? = null
    private var dialog: AlertDialog? = null
    private var lastError: String? = null
    private var lastErrorAt = 0L
    private var lastMissingFonts: List<String> = emptyList()
    private val fontStore by lazy { FontStore(File(filesDir, "subtitle-fonts")) }
    private var backCallback: android.window.OnBackInvokedCallback? = null
    private val hideControls = Runnable { if (!dragging) controlPanel.visibility = View.GONE }
    private var lastTrace = 0L
    private val gestureFence = GestureFence()
    private var selectionTrace: Pair<String?, Int>? = null
    /** Device log (tag DuoSub): states and counts only, never subtitle text. */
    private fun trace(message: String) { android.util.Log.i("DuoSub", message) }

    override fun onCreate(state: Bundle?) {
        super.onCreate(state)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        window.decorView.windowInsetsController?.hide(WindowInsets.Type.systemBars())
        stage = FrameLayout(this).apply { setBackgroundColor(Color.BLACK) }
        surface = SurfaceView(this)
        overlay = SubtitleOverlayView(this)
        selection = SelectionView(this)
        stage.addView(surface); stage.addView(overlay); stage.addView(selection)
        controls = LinearLayout(this)
        operations = LinearLayout(this)
        seek = SeekBar(this).apply { max = 10000 }
        controlPanel = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(0xc0222222.toInt())
            addView(seek)
            addView(HorizontalScrollView(this@WatchActivity).apply { addView(controls) })
        }
        caption = TextView(this).apply {
            setTextColor(Color.WHITE); textSize = 12f
            setSingleLine(true); ellipsize = android.text.TextUtils.TruncateAt.END
        }
        operationPanel = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(0xc0222222.toInt()); visibility = View.GONE
            addView(caption)
            addView(HorizontalScrollView(this@WatchActivity).apply { addView(operations) })
        }
        stage.addView(controlPanel, FrameLayout.LayoutParams(-1, -2, Gravity.BOTTOM))
        stage.addView(operationPanel, FrameLayout.LayoutParams(-1, -2, Gravity.TOP))
        banner = TextView(this).apply {
            text = DISCONNECTED; setTextColor(Color.WHITE)
            setBackgroundColor(0xdd662222.toInt()); visibility = View.GONE
        }
        stage.addView(banner, FrameLayout.LayoutParams(-1, -2, Gravity.TOP))
        setContentView(stage)
        if (android.os.Build.VERSION.SDK_INT >= 33) {
            backCallback = android.window.OnBackInvokedCallback { handleBack() }
            onBackInvokedDispatcher.registerOnBackInvokedCallback(
                android.window.OnBackInvokedDispatcher.PRIORITY_DEFAULT, backCallback!!)
        }
        sync = FrameSubtitleSync(overlay) { message -> main.post { error(message) } }
        val httpFactory = DataSource.Factory { PairedDataSource(client) }
        val sources = DefaultMediaSourceFactory(androidx.media3.datasource.DefaultDataSource.Factory(this, httpFactory))
        player = ExoPlayer.Builder(this).setMediaSourceFactory(sources).build()
        player.setVideoSurfaceView(surface)
        player.setVideoFrameMetadataListener(sync)
        player.addListener(object : Player.Listener {
            override fun onPlaybackStateChanged(state: Int) {
                if (state == Player.STATE_READY && !resumeApplied && player.duration > 0) {
                    resumeApplied = true
                    player.seekTo(resumePosition(savedPosition, player.duration))
                }
            }
            override fun onIsPlayingChanged(isPlaying: Boolean) { trace("playing=$isPlaying position=${player.currentPosition}") }
            override fun onVideoSizeChanged(size: VideoSize) { videoSize = size; layoutVideo() }
            override fun onPositionDiscontinuity(old: Player.PositionInfo, new: Player.PositionInfo, reason: Int) {
                trace("seek position=${new.positionMs} reason=$reason")
                sync.seek(new.positionMs); triggerPrefetch(); drawSelection()
            }
            override fun onPlayerError(error: androidx.media3.common.PlaybackException) { error(error.message ?: MainActivity.CONNECTION_ERROR) }
        })
        seek.setOnSeekBarChangeListener(object : SeekBar.OnSeekBarChangeListener {
            override fun onStartTrackingTouch(bar: SeekBar) {
                gestureFence.controlAt(android.os.SystemClock.uptimeMillis())
                dragging = true; main.removeCallbacks(hideControls)
            }
            override fun onStopTrackingTouch(bar: SeekBar) {
                dragging = false
                if (player.duration > 0) player.seekTo(player.duration * bar.progress / bar.max)
                showControls()
            }
            override fun onProgressChanged(bar: SeekBar, value: Int, fromUser: Boolean) {}
        })
        val detector = GestureDetector(this, object : GestureDetector.SimpleOnGestureListener() {
            override fun onDown(e: MotionEvent) = true
            override fun onSingleTapConfirmed(e: MotionEvent): Boolean { gesture(e.x, e.y, 1, false, e.downTime); return true }
            override fun onDoubleTap(e: MotionEvent): Boolean { gesture(e.x, e.y, 2, false, e.downTime); return true }
            override fun onLongPress(e: MotionEvent) { gesture(e.x, e.y, 1, true, e.downTime) }
        })
        // A full-stage touch plane includes letterbox bars; controls above it keep their own input.
        val touch = View(this)
        stage.addView(touch, 3, FrameLayout.LayoutParams(-1, -1))
        touch.setOnTouchListener { _, event -> detector.onTouchEvent(event) }
        stage.addOnLayoutChangeListener { _, _, _, _, _, _, _, _, _ -> layoutVideo() }
        // Banner visibility can change without changing the stage bounds.
        stage.viewTreeObserver.addOnGlobalLayoutListener { layoutOperationPanel() }
        buildBars(); showControls()
        val episode = intent.getStringExtra("episode")
        val project = intent.getStringExtra("project")
        if (episode == null || project == null) { finish(); return }
        expectedProject = project; expectedEpisode = episode
        io.execute {
            try {
                val settings = TabletSettings(this)
                client = settings.client()
                if (destroyed) { client.close(); return@execute }
                memoQueue = MemoQueue.forProject(filesDir, client.address.base, requireNotNull(settings.token), project)
                val volumes = TabletSettings.volumes(this)
                val local = DownloadStore(volumes, selectStorage(volumes, settings.storage)).local(project, episode)
                val localUri = local?.let { Uri.fromFile(it) } ?: Uri.parse(client.address.base + client.videoPath(episode))
                val skip = settings.skipSeconds
                val key = playbackPreferenceKey(client.address.base, requireNotNull(settings.token), project, episode)
                val saved = settings.playbackPosition(key)
                // Remove only the obsolete app font cache, on the IO worker.
                File(cacheDir, "tablet-fonts").deleteRecursively()
                main.post { if (!destroyed) {
                    positionSettings = settings; positionKey = key; savedPosition = saved
                    streaming = local == null; videoUri = localUri; skipSeconds = skip; ready = true
                    rebuildBars()
                } }
                val pc = client.state()
                deliverDiagnostics()
                if (pc.project != project || pc.episode != episode) throw java.io.IOException("电脑上打开的工程或集已经换了")
                main.post { if (!destroyed && player.mediaItemCount == 0) {
                    player.setMediaItem(MediaItem.fromUri(localUri)); player.prepare(); player.playWhenReady = active
                } }
                flushMemos()
            } catch (e: Exception) { main.post { connectionError(e) } }
            finally { main.post { if (ready) startLongPoll() } }
        }
        main.post(object : Runnable {
            override fun run() {
                if (destroyed) return
                lastShownText = shownSubtitle(snapshot, player.currentPosition)
                if (!dragging && player.duration > 0) seek.progress = (player.currentPosition * seek.max / player.duration).toInt()
                if (active && ready && !connected && !polling && android.os.SystemClock.elapsedRealtime() >= nextReconnect) {
                    reconnect()
                }
                val now = android.os.SystemClock.elapsedRealtime()
                if (player.isPlaying && now - lastPositionSave >= 5000) savePosition()
                if (player.isPlaying && now - lastTrace >= 10000) {
                    lastTrace = now
                    val counters = player.videoDecoderCounters?.also { it.ensureUpdated() }
                    val render = sync.stats.summary(now)
                    trace("position=${player.currentPosition} rendered=${counters?.renderedOutputBufferCount} " +
                        "dropped=${counters?.droppedBufferCount} subtitle5s count=${render.count} " +
                        "avg=%.1f p95=%.1f max=%.1f ms".format(render.average, render.p95, render.maximum))
                }
                triggerPrefetch()
                main.postDelayed(this, 500)
            }
        })
    }

    /** Only this thread fetches/loads snapshots; the edit executor never waits on long-poll IO. */
    private fun startLongPoll() {
        if (longPoll != null || destroyed) return
        longPoll = Thread({
            var since: Long? = null
            try {
                while (!destroyed) {
                    if (!active || !connected) { Thread.sleep(100); continue }
                    try {
                        val next = client.subtitle(since, 10)
                        if (destroyed) break
                        loadSnapshot(next)
                        since = next.revision
                    } catch (_: OutOfMemoryError) {
                        since = null
                        main.post { error(SUBTITLE_MEMORY_ERROR) }
                        Thread.sleep(2000)
                    } catch (e: Exception) {
                        if (destroyed || e is InterruptedException) break
                        val failure = subtitleFailure(e)
                        // Revision numbers restart with the PC application: after a lost connection ask for
                        // the full snapshot again instead of trusting an old number.
                        if (failure == SubtitleFailure.DISCONNECT) since = null
                        val handled = java.util.concurrent.CountDownLatch(1)
                        main.post {
                            try { connectionError(e) } finally { handled.countDown() }
                        }
                        // Do not issue another request before the UI has taken the disconnect path.
                        handled.await()
                        if (failure.retryDelayMs > 0) Thread.sleep(failure.retryDelayMs)
                    }
                }
            } catch (_: InterruptedException) { /* Activity destruction interrupts waits and retry delays. */ }
        }, "tablet-subtitle-poll").also { it.start() }
    }

    /** Main-thread scheduling with a single in-flight geometry request and captured revision ownership. */
    private fun triggerPrefetch() {
        if (destroyed || !active || !connected || prefetchBusy) return
        if (android.os.SystemClock.elapsedRealtime() < nextPrefetchTry) return
        val store = geometry ?: return
        val window = prefetchWindow(store, player.currentPosition, prefetchCurrent) ?: return
        prefetchBusy = true
        prefetch.execute {
            var accepted = false
            try {
                accepted = store.accept(client.json("/v1/geometry?t=${window.startMs}&span=${window.spanMs}"), window)
                main.post { if (!destroyed && geometry === store && accepted) drawSelection() }
            } catch (e: Exception) { main.post { connectionError(e) } }
            finally { main.post { if (!destroyed) {
                prefetchBusy = false
                if (accepted && geometry === store && window.spanMs == 0L) prefetchCurrent = false
                nextPrefetchTry = if (accepted || geometry !== store) 0 else android.os.SystemClock.elapsedRealtime() + 2000
                triggerPrefetch()
            } } }
        }
    }

    /** Runs only on the subtitle thread, including font files and snapshot parsing. */
    private fun loadSnapshot(next: SubtitleSnapshot) {
        if (destroyed) return
        if (next.unchanged) { sync.retryIfNeeded(); return }
        val loadStarted = android.os.SystemClock.elapsedRealtime()
        require(next.fonts.sumOf { it.size } <= 512L * 1024 * 1024)
        next.fonts.forEach { font ->
            require(Regex("[a-f0-9]{64}").matches(font.hash) && font.size in 0..64L * 1024 * 1024)
            if (!fontStore.has(font)) {
                val download = File(fontStore.root, font.hash + ".download")
                try {
                    VideoDownloader(client, 64L * 1024 * 1024).download("/v1/fonts/${font.hash}", download)
                    if (download.length() != font.size || fileHash(download) != font.hash) {
                        throw java.io.IOException("字体下载不完整，稍后自动重试")
                    }
                    fontStore.accept(font, download)
                } finally { download.delete(); File(download.path + ".json").delete() }
            }
        }
        // Families the PC cannot send now are drawn with the copy this tablet received before, if any.
        val (files, missing) = fontStore.select(next.fonts, next.missingFonts)
        sync.load(requireNotNull(next.ass).toByteArray(Charsets.UTF_8), files, next.revision)
        main.post { if (!destroyed) {
            trace("subtitle revision=${next.revision} events=${next.eventTable.events.size} fonts=${files.size} missing=${missing.size} parseMs=${next.parseMs} prepareMs=${android.os.SystemClock.elapsedRealtime() - loadStarted}")
            snapshot = next; geometry = GeometryStore(next); group = null
            prefetchCurrent = true; nextPrefetchTry = 0
            sync.request(player.currentPosition)
            drawSelection(); refreshGroup(); rebuildBars(); triggerPrefetch()
            if (connected) banner.visibility = View.GONE
            if (missing.isNotEmpty() && missing != lastMissingFonts) {
                Toast.makeText(this, "电脑上找不到字体：" + missing.joinToString("、") + "，平板先用系统字体显示",
                    Toast.LENGTH_LONG).show()
            }
            lastMissingFonts = missing
        } }
    }

    private fun error(message: String?) {
        if (destroyed) return
        val text = message ?: MainActivity.CONNECTION_ERROR
        val now = android.os.SystemClock.elapsedRealtime()
        if (text != lastError || now - lastErrorAt > 5000) {
            Toast.makeText(this, text, Toast.LENGTH_SHORT).show(); lastError = text; lastErrorAt = now
        }
    }
    private fun connectionError(cause: Exception) {
        if (destroyed) return
        trace("error ${cause.javaClass.simpleName}: ${cause.message?.take(200)}")
        if (cause is TabletHttpException && cause.transient) {
            // Still preparing or briefly busy: say so in the top line while there are no subtitles yet.
            if (snapshot == null && connected) { banner.text = cause.message; banner.visibility = View.VISIBLE }
            return
        }
        if (subtitleFailure(cause) == SubtitleFailure.DISCONNECT) disconnect()
        // The disconnected banner covers transport failures, including automatic retries.
        // HTTP errors already carry actionable Chinese text and still need their own prompt.
        if (cause is java.io.IOException && cause !is TabletHttpException) return
        error(cause.message)
    }
    private fun disconnect() {
        connected = false
        groupKey = null; editAfterGroup = false
        banner.text = DISCONNECTED; banner.visibility = View.VISIBLE
        if (streaming) player.pause()
        drawSelection()
        if (!memoOpen) dialog?.dismiss()
        nextReconnect = android.os.SystemClock.elapsedRealtime() + 5000
        rebuildBars()
    }
    private fun reconnect() {
        polling = true
        io.execute {
            try {
                val state = client.state()
                deliverDiagnostics()
                if (state.project != expectedProject || state.episode != expectedEpisode) {
                    main.post { if (!destroyed) disconnect() }
                    return@execute
                }
                flushMemos()
                main.post { if (!destroyed && active) {
                    connected = true; sync.frozen = false; banner.visibility = View.GONE
                    if (player.mediaItemCount == 0) player.setMediaItem(MediaItem.fromUri(videoUri))
                    if (player.playbackState == Player.STATE_IDLE) player.prepare()
                    sync.request(player.currentPosition); refreshGroup(); rebuildBars(); triggerPrefetch()
                } }
            } catch (e: Exception) { main.post { if (!destroyed) connectionError(e) } }
            finally { main.post { polling = false; nextReconnect = android.os.SystemClock.elapsedRealtime() + 5000 } }
        }
    }
    private fun deliverDiagnostics() {
        (application as TabletApplication).deliverDiagnostics(client) {
            main.post { if (!destroyed) Toast.makeText(this, DIAGNOSTICS_DELIVERED, Toast.LENGTH_SHORT).show() }
        }
    }
    private fun flushMemos() {
        if (memoQueue.pending().isEmpty()) return
        if (client.state().project != expectedProject) throw java.io.IOException("电脑上打开的工程已经换了")
        val count = memoQueue.flush { client.json("/v1/memos", it) }
        if (count > 0) main.post { if (!destroyed) Toast.makeText(this,
            "已把 ${count} 条 Memo 交给电脑", Toast.LENGTH_SHORT).show() }
    }
    private fun memoDialog() {
        if (dialog?.isShowing == true) return
        player.pause()
        val position = player.currentPosition.coerceAtLeast(0)
        lastShownText = shownSubtitle(snapshot, position)
        val gid = if (connected) selected else null
        val shown = if (connected) {
            group?.members?.sortedBy { if (it.lane == "translation") 0 else 1 }
                ?.joinToString(" / ") { visibleSubtitleText(it.text) } ?: lastShownText
        } else lastShownText
        val body = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; setPadding(24, 8, 24, 8) }
        val categories = RadioGroup(this)
        Memo.categories.forEachIndexed { i, label -> categories.addView(RadioButton(this).apply { id = i + 1; text = label }) }
        body.addView(categories)
        val input = EditText(this).apply {
            inputType = android.text.InputType.TYPE_CLASS_TEXT or android.text.InputType.TYPE_TEXT_FLAG_MULTI_LINE
            imeOptions = android.view.inputmethod.EditorInfo.IME_FLAG_NO_EXTRACT_UI
            setOnEditorActionListener { _, _, _ -> true }
        }
        body.addView(input)
        val memo = AlertDialog.Builder(this).setTitle("${position / 60000}:${"%02d".format(position / 1000 % 60)}　$shown")
            .setView(ScrollView(this).apply { addView(body) })
            .setPositiveButton("保存", null).setNegativeButton("取消", null).create()
        memoOpen = true; dialog = memo
        memo.setOnDismissListener { memoOpen = false; if (dialog === memo) dialog = null }
        memo.setOnShowListener {
            memo.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener {
                if (BaseInputConnection.getComposingSpanStart(input.text) >= 0) return@setOnClickListener
                val category = Memo.categories.getOrNull(categories.checkedRadioButtonId - 1)
                val text = input.text.toString()
                if (category == null && text.isBlank()) return@setOnClickListener
                val item = Memo.create(position, gid, category, text, shown)
                memo.getButton(AlertDialog.BUTTON_POSITIVE).isEnabled = false
                io.execute {
                    try {
                        memoQueue.add(item)
                        main.post { if (!destroyed) memo.dismiss() }
                        if (connected) flushMemos()
                    } catch (e: Exception) { main.post { if (!destroyed) {
                        connectionError(e); memo.getButton(AlertDialog.BUTTON_POSITIVE).isEnabled = true
                    } } }
                }
            }
        }
        memo.show()
    }

    private fun chooseReading(g: WatchGroup) {
        if (!connected || dialog?.isShowing == true) return
        player.pause()
        val members = g.members.filter { it.lane == "original" && it.id != null && visibleSubtitleText(it.text).isNotEmpty() }
        if (members.isEmpty()) return
        val body = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; setPadding(24, 8, 24, 8) }
        val list = AlertDialog.Builder(this).setTitle("读音")
            .setView(ScrollView(this).apply { addView(body) }).setNegativeButton("关闭", null).create()
        dialog = list
        list.setOnDismissListener { if (dialog === list) dialog = null }
        list.show()
        io.execute {
            try {
                val sentences = members.map { member ->
                    ReadingSentence.parse(requireNotNull(member.id), client.json(ReadingRequests.candidates(member.id, 0, 1)))
                }
                main.post { if (!destroyed && connected && dialog === list && list.isShowing) {
                    var opening = false
                    for (sentence in sentences) {
                        body.addView(TextView(this).apply { text = sentence.text })
                        for (word in sentence.words) body.addView(Button(this).apply {
                            text = word.label
                            minimumHeight = (48 * resources.displayMetrics.density).roundToInt()
                            setOnClickListener {
                                if (opening || !connected) return@setOnClickListener
                                opening = true
                                io.execute {
                                    try {
                                        val response = client.json(ReadingRequests.candidates(word.member, word.a, word.b))
                                        main.post { if (!destroyed && connected && dialog === list && list.isShowing) {
                                            list.dismiss()
                                            readingDialog(word.member, response) {
                                                if (!destroyed && active && connected && selected == g.id && dialog == null) chooseReading(g)
                                            }
                                        } }
                                    } catch (e: Exception) { main.post { connectionError(e) } }
                                    finally { main.post { opening = false } }
                                }
                            }
                        })
                    }
                } }
            } catch (e: Exception) { main.post { connectionError(e) } }
        }
    }
    /** [accepted] runs before the popup opens; a long press passes its selection here so kana presses do nothing. */
    private fun openReading(member: String, character: Int, accepted: (() -> Unit)? = null) {
        if (!connected) return
        if (accepted == null) player.pause()
        io.execute {
            try {
                var response = client.json(ReadingRequests.candidates(member, character, character + 1))
                // Kanji or not is decided on the PC's own text: display rules can make the ASS text differ from it.
                val point = response.optJSONObject("scope")?.optString("text").orEmpty()
                    .codePoints().toArray().getOrNull(character)
                if (point == null || Character.UnicodeScript.of(point) != Character.UnicodeScript.HAN) return@execute
                // The PC returns its word/annotation spans. Use the containing word for a kanji hit.
                val spans = response.optJSONObject("scope")?.optJSONArray("spans")
                if (spans != null) for (i in 0 until spans.length()) {
                    val span = spans.getJSONObject(i)
                    if (span.getInt("a") <= character && character < span.getInt("b")) {
                        response = client.json(ReadingRequests.candidates(member, span.getInt("a"), span.getInt("b")))
                        break
                    }
                }
                val initial = response
                main.post { if (!destroyed && connected) { accepted?.invoke(); readingDialog(member, initial) } }
            } catch (e: Exception) { main.post { connectionError(e) } }
        }
    }
    private fun readingDialog(member: String, initial: JSONObject, closed: (() -> Unit)? = null) {
        val original = ReadingRange.parse(initial)
        var response = initial
        var range = original
        var pending: JSONObject? = null
        val body = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; setPadding(24, 8, 24, 8) }
        val preview = TextView(this); body.addView(preview)
        val scope = Spinner(this).apply { adapter = ArrayAdapter(this@WatchActivity,
            android.R.layout.simple_spinner_dropdown_item, ReadingRequests.scopeLabels) }
        body.addView(scope)
        val candidates = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }; body.addView(candidates)
        val input = EditText(this).apply {
            hint = "假名或罗马字"; setSingleLine(true)
            imeOptions = android.view.inputmethod.EditorInfo.IME_FLAG_NO_EXTRACT_UI
            setOnEditorActionListener { _, _, _ -> true }
        }
        body.addView(input)
        val previous = Button(this).apply { text = "◀ 并入前一个词" }; body.addView(previous)
        val next = Button(this).apply { text = "并入后一个词 ▶" }; body.addView(next)
        val restore = Button(this).apply { text = "还原范围" }; body.addView(restore)
        val hide = Button(this).apply { text = "不标注" }; body.addView(hide)
        val popup = AlertDialog.Builder(this).setTitle("读音").setView(ScrollView(this).apply { addView(body) })
            .setPositiveButton("确定", null).setNegativeButton("取消", null).create()
        dialog = popup
        fun submit(reading: String?, typed: Boolean) {
            if (!connected || working || BaseInputConnection.getComposingSpanStart(input.text) >= 0) return
            if (reading != null && reading.isBlank()) return
            if (pending == null) pending = ReadingRequests.apply(member, range, reading, typed, scope.selectedItemPosition)
            input.isEnabled = false; scope.isEnabled = false
            previous.isEnabled = false; next.isEnabled = false; restore.isEnabled = false; hide.isEnabled = false
            for (i in 0 until candidates.childCount) candidates.getChildAt(i).isEnabled = false
            operate(listOf(requireNotNull(pending))) { popup.dismiss() }
        }
        fun render() {
            range = ReadingRange.parse(response)
            val sourceText = response.optJSONObject("scope")?.optString("text").orEmpty()
            preview.text = readingRangeText(sourceText, range.a, range.b)
            popup.setTitle("读音：${preview.text}")
            candidates.removeAllViews()
            range.candidates.forEach { value -> candidates.addView(Button(this).apply {
                text = value; setOnClickListener { submit(value, false) }
            }) }
            input.setText("")
            previous.isEnabled = response.optJSONObject("ranges")?.has("previous") == true
            next.isEnabled = response.optJSONObject("ranges")?.has("next") == true
            restore.isEnabled = range.a != original.a || range.b != original.b
        }
        fun load(a: Int, b: Int, suggested: ReadingRange? = null) {
            if (working || pending != null) return
            working = true; rebuildBars()
            previous.isEnabled = false; next.isEnabled = false; restore.isEnabled = false
            io.execute {
                try {
                    val result = client.json(ReadingRequests.candidates(member, a, b))
                    // Neighbour candidates are computed specifically for the merged range by the PC.
                    if (suggested != null) result.put("candidates", org.json.JSONArray(suggested.candidates))
                    main.post { if (!destroyed && connected && popup.isShowing) { response = result; render() } }
                } catch (e: Exception) { main.post { connectionError(e) } }
                finally { main.post { working = false; rebuildBars() } }
            }
        }
        previous.setOnClickListener { response.getJSONObject("ranges").getJSONObject("previous").let {
            val target = ReadingRange.parse(it); load(target.a, target.b, target)
        } }
        next.setOnClickListener { response.getJSONObject("ranges").getJSONObject("next").let {
            val target = ReadingRange.parse(it); load(target.a, target.b, target)
        } }
        restore.setOnClickListener { load(original.a, original.b) }
        hide.setOnClickListener { submit(null, false) }
        popup.setOnDismissListener {
            if (dialog === popup) dialog = null
            closed?.invoke()
        }
        popup.setOnShowListener { popup.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener { submit(input.text.toString(), true) } }
        render(); popup.show()
    }
    private fun showControls() {
        rebuildBars()
        controlPanel.visibility = if (selected == null) View.VISIBLE else View.GONE
        main.removeCallbacks(hideControls); if (selected == null) main.postDelayed(hideControls, 3000)
    }
    private fun skip(direction: Int) {
        val max = player.duration.takeIf { it > 0 } ?: Long.MAX_VALUE
        player.seekTo((player.currentPosition + direction * skipSeconds * 1000L).coerceIn(0, max)); showControls()
    }
    private fun gesture(x: Float, y: Float, taps: Int, longPress: Boolean, downTime: Long) {
        if (!gestureFence.accepts(downTime)) { trace("gesture ignored: predates control action"); return }
        if (working || !ready) return
        if (!connected) {
            when (classifyGesture(taps, longPress, false, false, x, stage.width)) {
                WatchGesture.TOGGLE -> { if (player.isPlaying) player.pause() else if (!streaming) player.play(); showControls() }
                WatchGesture.BACKWARD -> if (!streaming) skip(-1)
                WatchGesture.FORWARD -> if (!streaming) skip(1)
                else -> Unit
            }
            return
        }
        val position = player.currentPosition.coerceAtLeast(0)
        val store = geometry
        val local = localTapHits(store, position)
        if (local != null) { applyGesture(local, x, y, taps, longPress); return }
        trace("gesture waits for the PC: no geometry at $position")
        val revision = snapshot?.revision
        working = true; rebuildBars()
        io.execute {
            try {
                val result = client.json("/v1/geometry?t=$position&span=0")
                main.post { if (!destroyed) {
                    working = false
                    if (gestureFence.accepts(downTime) && connected && snapshot?.revision == revision &&
                            (revision == null || result.getLong("revision") == revision)) {
                        store?.accept(result, GeometryWindow(position, 0))
                        val currentHits = store?.hits(position) ?: snapshot?.let { geometryHits(result, it) }.orEmpty()
                        applyGesture(currentHits, x, y, taps, longPress)
                    }
                    rebuildBars()
                } }
            } catch (e: Exception) { main.post { working = false; connectionError(e); rebuildBars() } }
        }
    }
    private fun applyGesture(hits: List<SubtitleHit>, x: Float, y: Float, taps: Int, longPress: Boolean) {
        val hit = snapshot?.let { hitSubtitle(hits, x, y, videoRect(), it.width, it.height, longPress) }
        val kind = classifyGesture(taps, longPress, hit != null, selected != null, x, stage.width)
        trace("gesture $kind taps=$taps long=$longPress hits=${hits.size} group=${hit?.group} character=${hit?.character}")
        when (kind) {
            WatchGesture.SELECT -> select(hit!!.group)
            WatchGesture.EDIT -> select(hit!!.group, true)
            WatchGesture.READING -> readingHit(hit!!)
            WatchGesture.DESELECT_PLAY -> { selected = null; group = null; groupKey = null; editAfterGroup = false; drawSelection(); player.play() }
            WatchGesture.TOGGLE -> { if (player.isPlaying) player.pause() else player.play(); showControls() }
            WatchGesture.BACKWARD -> skip(-1)
            WatchGesture.FORWARD -> skip(1)
            WatchGesture.NONE -> Unit
        }
        rebuildBars()
    }
    private fun select(gid: String, edit: Boolean = false) {
        trace("select group=$gid position=${player.currentPosition} edit=$edit")
        player.pause()
        if (selected != gid) { selected = gid; group = null; groupKey = null; editAfterGroup = false }
        drawSelection(); rebuildBars()
        val detail = group
        if (edit && detail != null) editDialog(detail)
        else { editAfterGroup = editAfterGroup || edit; refreshGroup() }
    }
    private fun refreshGroup() {
        if (!connected || destroyed) return
        val gid = selected ?: run { groupKey = null; editAfterGroup = false; return }
        val key = snapshot?.revision to gid
        if (groupKey == key) return
        // Identity also rejects an old response after selecting A, then B, then A again.
        groupKey = key
        io.execute {
            try {
                val next = WatchGroup.parse(client.json("/v1/groups/${TabletClient.component(gid)}"))
                main.post { if (!destroyed && connected && groupKey === key && selected == gid) {
                    trace("group $gid members=${next.members.size} previous=${next.previous} next=${next.next}")
                    group = next; rebuildBars()
                    if (editAfterGroup) { editAfterGroup = false; editDialog(next) }
                } }
            } catch (e: Exception) { main.post { if (groupKey === key) { groupKey = null; connectionError(e) } } }
        }
    }
    private fun readingHit(hit: SubtitleHit) {
        val character = hit.character ?: return
        openReading(hit.member, character) { select(hit.group) }
    }
    private fun button(row: LinearLayout, text: String, enabled: () -> Boolean = { true }, action: () -> Unit): Button =
        Button(this).apply {
            this.text = text; isAllCaps = false
            minimumHeight = (48 * resources.displayMetrics.density).roundToInt()
            setOnClickListener {
                gestureFence.controlAt(android.os.SystemClock.uptimeMillis())
                trace("button=$text position=${player.currentPosition} selected=$selected")
                action()
            }; row.addView(this)
            barButtons.add(this to { ready && enabled() && (!working || text == "Memo") &&
                (row !== operations || connected || text == "Memo") })
        }

    private fun buildBars() {
        button(controls, "⏪", { connected || !streaming }) { skip(-1) }
        button(controls, "⏯", { connected || !streaming }) { if (player.isPlaying) player.pause() else player.play(); showControls() }
        button(controls, "⏩", { connected || !streaming }) { skip(1) }
        button(controls, "上一组", { connected && previousGroup != null }) { previousGroup?.let { navigate(it, snapshot?.eventTable?.groupTimes.orEmpty()) } }
        button(controls, "下一组", { connected && nextGroup != null }) { nextGroup?.let { navigate(it, snapshot?.eventTable?.groupTimes.orEmpty()) } }
        button(controls, "Memo") { memoDialog() }
        // The protocol exposes no PC undo-stack inventory; keep these available and let the PC decide.
        button(controls, "撤销", { connected }) { operate(listOf(WatchOps.request("undo"))) }
        button(controls, "重做", { connected }) { operate(listOf(WatchOps.request("redo"))) }
        button(operations, "改字", { group != null }) { group?.let { editDialog(it) } }
        button(operations, "读音", { group?.members?.any { it.lane == "original" } == true }) { group?.let { chooseReading(it) } }
        button(operations, "拆分", { group?.members?.isNotEmpty() == true }) { group?.let { editDialog(it) } }
        button(operations, "与上一组合并", { group?.previous != null }) { group?.let { operate(listOf(WatchOps.group("merge_previous", it.id))) } }
        button(operations, "合并", { group?.next != null }) { group?.let { operate(listOf(WatchOps.group("merge", it.id))) } }
        val boundary = button(operations, "分界 ▸", { group?.let { it.previous != null || it.next != null } == true }) {}
        boundary.setOnClickListener {
            gestureFence.controlAt(android.os.SystemClock.uptimeMillis())
            val current = group ?: return@setOnClickListener
            PopupMenu(this, boundary).apply {
                val commands = listOf("开头一段 → 上一组" to "head_to_prev", "结尾一段 → 下一组" to "tail_to_next",
                    "拿回上一组结尾一段" to "take_from_prev", "拿回下一组开头一段" to "take_from_next")
                commands.forEachIndexed { i, item ->
                    menu.add(0, i, i, item.first).isEnabled = if (i == 0 || i == 2) current.previous != null else current.next != null
                }
                setOnMenuItemClickListener { operate(listOf(WatchOps.group(commands[it.itemId].second, current.id))); true }; show()
            }
        }
        button(operations, "隐藏", { group?.isHidden == false }) { group?.let { operate(listOf(WatchOps.group("hide_group", it.id))) } }
        button(operations, "✓ 确认", { group?.confirmed == false }) { group?.let { operate(listOf(WatchOps.group("confirm", it.id))) } }
        button(operations, "Memo") { memoDialog() }
        restoreButton = button(operations, "恢复显示（0 处）", { group?.hidden?.isNotEmpty() == true }) {
            val g = group ?: return@button
            dialog = AlertDialog.Builder(this).setTitle("恢复显示")
                .setItems(g.hidden.map { it.second }.toTypedArray()) { _, which ->
                    operate(listOf(WatchOps.request("restore_filler", JSONObject().put("gid", g.id).put("id", g.hidden[which].first))))
                }.setNegativeButton("取消", null).create().also { it.show() }
        }
        button(operations, "撤销", { connected }) { operate(listOf(WatchOps.request("undo"))) }
        button(operations, "重做", { connected }) { operate(listOf(WatchOps.request("redo"))) }
    }

    private fun rebuildBars() {
        if (!::restoreButton.isInitialized || destroyed) return
        val times = snapshot?.eventTable?.groupTimes.orEmpty()
        previousGroup = group?.previous ?: if (selected == null) times.filterValues { it < player.currentPosition - 100 }.maxByOrNull { it.value }?.key else null
        nextGroup = group?.next ?: if (selected == null) times.filterValues { it > player.currentPosition + 100 }.minByOrNull { it.value }?.key else null
        previousGroup = previousGroup?.takeIf { times.containsKey(it) }
        nextGroup = nextGroup?.takeIf { times.containsKey(it) }
        barButtons.forEach { (button, enabled) -> button.isEnabled = enabled() }
        seek.isEnabled = ready && (connected || !streaming)
        operationPanel.visibility = if (selected == null) View.GONE else View.VISIBLE
        caption.text = selected?.let { gid -> selectionCaption(group?.members ?: snapshot?.eventTable?.selectionMembers(gid).orEmpty()) }.orEmpty()
        if (selected != null) { main.removeCallbacks(hideControls); controlPanel.visibility = View.GONE }
        layoutOperationPanel()
        val count = group?.hidden?.size ?: 0
        restoreButton.text = "恢复显示（${count} 处）"
        restoreButton.visibility = if (count > 0) View.VISIBLE else View.GONE
    }
    private fun navigate(gid: String, times: Map<String, Long>) {
        trace("navigate group=$gid target=${times[gid]} position=${player.currentPosition}")
        times[gid]?.let { player.seekTo(it) }; select(gid); showControls()
    }

    private fun operate(requests: List<JSONObject>, completed: (() -> Unit)? = null) {
        if (working || !connected) return
        trace("op start names=${requests.joinToString(",") { it.optString("op") }}")
        working = true; rebuildBars()
        io.execute {
            try {
                val state = client.state()
                if (state.project != expectedProject || state.episode != expectedEpisode)
                    throw java.io.IOException("电脑上打开的工程或集已经换了")
                for (request in requests) {
                    val reply = client.json("/v1/ops", request)
                    trace("op ${request.optString("op")} ok=${reply.optBoolean("ok")} select=${reply.opt("select")}")
                    require(reply.getBoolean("ok")) { reply.optString("message") }
                    val returnedSelection = if (reply.isNull("select")) null else reply.getString("select")
                    main.post { if (!destroyed) {
                        if (selected != returnedSelection) {
                            selected = returnedSelection; group = null; groupKey = null
                        }
                        editAfterGroup = false; drawSelection()
                    } }
                }
                main.post { if (!destroyed) {
                    // The PC document has already changed; the detail fetched for the old subtitles is stale
                    // even though the new subtitle revision has not arrived yet.
                    working = false; group = null; groupKey = null
                    rebuildBars(); completed?.invoke(); refreshGroup()
                } }
            } catch (e: Exception) { main.post { if (!destroyed) {
                working = false; connectionError(e); rebuildBars(); refreshGroup()
            } } }
        }
    }

    private fun editDialog(g: WatchGroup) {
        if (dialog?.isShowing == true) return
        player.pause()
        val body = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; setPadding(24, 8, 24, 8) }
        val inputs = mutableListOf<Pair<GroupMember, EditText>>()
        for ((lane, label) in listOf("translation" to "翻译", "original" to "原声")) {
            val members = g.members.filter { it.lane == lane }
            body.addView(TextView(this).apply { text = label })
            members.forEach { member ->
                val input = EditText(this).apply {
                    setText(member.text); minLines = 1; maxLines = 4
                    inputType = android.text.InputType.TYPE_CLASS_TEXT or android.text.InputType.TYPE_TEXT_FLAG_MULTI_LINE
                    imeOptions = android.view.inputmethod.EditorInfo.IME_FLAG_NO_EXTRACT_UI or android.view.inputmethod.EditorInfo.IME_ACTION_NONE
                    // No Enter/editor action submits, even if an IME emits DONE while composing.
                    setOnEditorActionListener { _, _, _ -> true }
                }
                inputs.add(member to input); body.addView(input)
            }
        }
        val split = Button(this).apply { text = "在光标处拆分" }; body.addView(split)
        // The current PC contract accepts cursors for the first member of each lane.
        // Do not silently apply another member's cursor to that first member.
        inputs.forEach { (member, input) -> input.setOnFocusChangeListener { _, focused ->
            if (focused) split.isEnabled = inputs.firstOrNull { it.first.lane == member.lane }?.second === input
        } }
        val edit = AlertDialog.Builder(this).setView(ScrollView(this).apply { addView(body) })
            .setPositiveButton("确定", null).setNegativeButton("取消", null).create()
        dialog = edit
        // Preserve IDs after an ambiguous timeout. Retrying this dialog replays the
        // same immutable requests, which the PC deduplicates (including split).
        var pending: List<JSONObject>? = null
        fun submit(doSplit: Boolean) {
            if (working || inputs.any { BaseInputConnection.getComposingSpanStart(it.second.text) >= 0 }) return
            val requests = inputs.filter { it.first.text != it.second.text.toString() }
                .map { WatchOps.edit(g.id, it.first, it.second.text.toString()) }.toMutableList()
            if (doSplit) {
                fun cursor(lane: String): Int? = inputs.firstOrNull { it.first.lane == lane }?.second?.let {
                    visibleCursor(it.text.toString(), it.selectionStart)
                }
                requests.add(WatchOps.split(g.id, cursor("original"), cursor("translation")))
            }
            (getSystemService(INPUT_METHOD_SERVICE) as InputMethodManager).hideSoftInputFromWindow(body.windowToken, 0)
            if (pending == null) pending = requests
            inputs.forEach { it.second.isEnabled = false }
            operate(pending!!) { edit.dismiss() }
        }
        edit.setOnShowListener {
            edit.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener { submit(false) }
            split.setOnClickListener { submit(true) }
        }
        edit.setOnDismissListener { if (dialog === edit) dialog = null }
        edit.show()
    }

    private fun videoRect() = VideoRect(overlay.left.toFloat(), overlay.top.toFloat(), overlay.width.toFloat(), overlay.height.toFloat())
    private fun drawSelection() {
        val snap = snapshot
        selection.boxes = if (snap == null || !connected) emptyList() else geometry?.hits(player.currentPosition).orEmpty().filter { it.group == selected && it.character == null }
            .map { it.box.screen(VideoRect(0f, 0f, overlay.width.toFloat(), overlay.height.toFloat()), snap.width, snap.height) }
        val state = selected to selection.boxes.size
        if (state != selectionTrace) {
            selectionTrace = state
            trace("selection group=$selected boxes=${selection.boxes.size} position=${player.currentPosition}")
        }
        layoutOperationPanel()
    }
    private fun layoutOperationPanel() {
        val snap = snapshot
        val boxes = geometry?.hits(player.currentPosition).orEmpty()
            .filter { it.group == selected && it.character == null }.map { it.box }
        val top = operationBarAtTop(boxes, snap?.height ?: 0)
        val params = operationPanel.layoutParams as FrameLayout.LayoutParams
        val gravity = if (top) Gravity.TOP else Gravity.BOTTOM
        val margin = if (top && banner.visibility == View.VISIBLE) banner.height else 0
        if (params.gravity != gravity || params.topMargin != margin) {
            params.gravity = gravity; params.topMargin = margin; operationPanel.layoutParams = params
        }
    }
    private fun layoutVideo() {
        val rect = letterbox(stage.width, stage.height, videoSize.width, videoSize.height, videoSize.pixelWidthHeightRatio)
        if (rect.width <= 0 || rect.height <= 0) return
        val width = rect.width.roundToInt(); val height = rect.height.roundToInt()
        val key = "$width,$height,${videoSize.width},${videoSize.height},${videoSize.pixelWidthHeightRatio}"
        if (overlay.tag == key) return
        overlay.tag = key
        listOf(surface, overlay, selection).forEach { view -> view.layoutParams = FrameLayout.LayoutParams(width, height).apply {
            leftMargin = rect.left.roundToInt(); topMargin = rect.top.roundToInt()
        } }
        sync.configure(width, height, videoSize.width, videoSize.height, videoSize.pixelWidthHeightRatio)
        sync.request(player.currentPosition); selection.post { drawSelection() }
    }
    @Deprecated("Activity back handling")
    override fun onBackPressed() { handleBack() }
    private fun handleBack() {
        gestureFence.controlAt(android.os.SystemClock.uptimeMillis())
        when {
            dialog?.isShowing == true -> dialog?.dismiss()
            selected != null -> { selected = null; group = null; groupKey = null; editAfterGroup = false; drawSelection(); rebuildBars() }
            else -> finish()
        }
    }
    override fun onConfigurationChanged(configuration: android.content.res.Configuration) {
        super.onConfigurationChanged(configuration)
        overlay.tag = null
        stage.post { layoutVideo(); layoutOperationPanel() }
    }
    private fun savePosition() {
        val settings = positionSettings ?: return
        val key = positionKey ?: return
        if (!resumeApplied) return
        val position = player.currentPosition.coerceAtLeast(0)
        lastPositionSave = android.os.SystemClock.elapsedRealtime()
        positionWriter.execute {
            try { settings.savePlaybackPosition(key, position) }
            catch (e: Exception) { main.post { error(e.message) } }
        }
    }
    override fun onStart() { super.onStart(); active = true }
    override fun onStop() { active = false; savePosition(); player.pause(); super.onStop() }
    override fun onDestroy() {
        if (android.os.Build.VERSION.SDK_INT >= 33) backCallback?.let {
            onBackInvokedDispatcher.unregisterOnBackInvokedCallback(it)
        }
        destroyed = true; dialog?.dismiss(); main.removeCallbacksAndMessages(null)
        longPoll?.interrupt(); prefetch.shutdownNow(); io.shutdownNow(); positionWriter.shutdown()
        // Socket shutdown may wait for a transport lock held by a pending read.
        Thread({ if (::client.isInitialized) client.close() }, "tablet-http-close").start()
        player.clearVideoFrameMetadataListener(sync); player.release(); sync.close(); super.onDestroy()
    }
}

/** Media3 uses the same pinned, redirect-rejecting transport as the JSON client. */
@UnstableApi
private class PairedDataSource(private val client: TabletClient) : BaseDataSource(true) {
    private var reply: HttpReply? = null
    private var input: InputStream? = null
    private var uri: Uri? = null
    private var remaining = C.LENGTH_UNSET.toLong()
    override fun open(dataSpec: DataSpec): Long {
        transferInitializing(dataSpec)
        require(dataSpec.uri.toString().startsWith(client.address.base + "/v1/"))
        val path = dataSpec.uri.toString().removePrefix(client.address.base)
        val end = if (dataSpec.length == C.LENGTH_UNSET.toLong()) "" else (dataSpec.position + dataSpec.length - 1).toString()
        try {
            val response = client.open(path, headers = mapOf("Range" to "bytes=${dataSpec.position}-$end"))
            reply = response
            require(response.status == 206 || (response.status == 200 && dataSpec.position == 0L))
            if (response.status == 206) require(response.header("Content-Range")?.startsWith("bytes ${dataSpec.position}-") == true)
            remaining = response.header("Content-Length")?.toLong() ?: C.LENGTH_UNSET.toLong()
            input = response.input(); uri = dataSpec.uri; transferStarted(dataSpec)
            return remaining
        } catch (error: Exception) { input?.close(); reply?.close(); input = null; reply = null; throw error }
    }
    override fun read(buffer: ByteArray, offset: Int, length: Int): Int {
        if (length == 0) return 0
        if (remaining == 0L) return C.RESULT_END_OF_INPUT
        val count = requireNotNull(input).read(buffer, offset, if (remaining < 0) length else minOf(length.toLong(), remaining).toInt())
        if (count > 0) { if (remaining >= 0) remaining -= count; bytesTransferred(count) }
        return count
    }
    override fun getUri(): Uri? = uri
    override fun close() {
        try { input?.close() } finally {
            reply?.close(); input = null; reply = null
            if (uri != null) { uri = null; transferEnded() }
        }
    }
}
