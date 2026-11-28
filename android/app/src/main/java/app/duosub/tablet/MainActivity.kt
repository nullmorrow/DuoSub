package app.duosub.tablet

import android.app.Activity
import android.app.AlertDialog
import android.content.Intent
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.text.InputType
import android.text.format.Formatter
import android.widget.*
import java.util.concurrent.Executors
import org.json.JSONObject

class MainActivity : Activity() {
    private lateinit var settings: TabletSettings
    private lateinit var root: LinearLayout
    private lateinit var status: TextView
    private var client: TabletClient? = null
    private val main = Handler(Looper.getMainLooper())
    private val io = Executors.newSingleThreadExecutor()
    private var busy = false
    private var active = false
    private var destroyed = false
    private var listing = false
    private var refreshing = false
    private var renderedRows: String? = null
    private var project = ""

    override fun onCreate(state: Bundle?) {
        super.onCreate(state)
        settings = TabletSettings(this)
        client = settings.address?.let { settings.client() }
        if (client == null) pairing() else episodes()
        if (android.os.Build.VERSION.SDK_INT >= 33) {
            onBackInvokedDispatcher.registerOnBackInvokedCallback(android.window.OnBackInvokedDispatcher.PRIORITY_DEFAULT) {
                navigateBack()
            }
        }
    }

    private fun screen(title: String): TextView {
        root = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; setPadding(24, 24, 24, 24) }
        val heading = TextView(this).apply { text = title; textSize = 24f }
        root.addView(heading)
        status = TextView(this)
        root.addView(status)
        setContentView(ScrollView(this).apply { addView(root) })
        return heading
    }
    private fun button(label: String, parent: LinearLayout = root, action: () -> Unit) {
        parent.addView(Button(this).apply { text = label; isAllCaps = false; setOnClickListener { if (!busy) action() } })
    }
    private fun work(action: () -> Unit) {
        if (busy || destroyed) return
        busy = true
        io.execute {
            try { action() } catch (error: Exception) {
                val text = (error as? TabletHttpException)?.message ?: CONNECTION_ERROR
                main.post { if (!destroyed) status.text = text }
            } finally { main.post { busy = false } }
        }
    }
    private fun store(): DownloadStore {
        val volumes = TabletSettings.volumes(this)
        return DownloadStore(volumes, selectStorage(volumes, settings.storage))
    }
    private fun pairing() {
        listing = false
        screen(getString(R.string.app_name))
        val address = EditText(this).apply {
            hint = "电脑地址"; inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            setSingleLine(true)
        }
        val code = EditText(this).apply { hint = "配对码"; inputType = InputType.TYPE_CLASS_NUMBER; setSingleLine(true) }
        root.addView(address); root.addView(code)
        button("配对") {
            val addressText = address.text.toString()
            val codeText = code.text.toString()
            work {
                require(Regex("[0-9]{6}").matches(codeText))
                val pc = PcAddress.parse(addressText)
                val result = TabletClient(pc).use { it.json("/v1/pair", JSONObject().put("code", codeText)
                    .put("device_name", android.os.Build.MODEL)) }
                settings.pair(pc, result.getString("token"))
                client = settings.client()
                main.post { if (!destroyed) episodes() }
            }
        }
    }
    private fun episodes() {
        listing = true; renderedRows = null
        screen(project.ifEmpty { getString(R.string.app_name) }).setOnLongClickListener {
            startActivity(Intent(this, PrototypeActivity::class.java)); true
        }
        button("设置") { showSettings() }
        refresh()
    }
    /**
     * The list refreshes every two seconds. It must not count as "busy": a tap on an episode during a refresh
     * used to be dropped without any sign (seen on the device, 2026-11-10). The single IO thread still runs
     * the refresh and the tapped action one after the other.
     */
    private fun refresh() {
        val pc = client ?: return
        if (refreshing || destroyed) return
        refreshing = true
        io.execute { try {
            val storage = store()
            settings.moving?.let { target ->
                val destination = storage.volumes.firstOrNull { it.base.absolutePath == target }
                    ?: error("Storage unavailable")
                storage.moveTo(destination)
                settings.storage = target; settings.moving = null
            }
            val state = pc.state()
            (application as TabletApplication).deliverDiagnostics(pc) {
                main.post { if (!destroyed) Toast.makeText(this, DIAGNOSTICS_DELIVERED, Toast.LENGTH_SHORT).show() }
            }
            val delivered = MemoQueue.forProject(filesDir, pc.address.base, requireNotNull(settings.token), state.project)
                .flush { pc.json("/v1/memos", it) }
            if (delivered > 0) main.post { if (!destroyed) Toast.makeText(this,
                "已把 ${delivered} 条 Memo 交给电脑", Toast.LENGTH_SHORT).show() }
            val items = pc.episodes()
            main.post { if (!destroyed && listing) { project = state.project; renderEpisodes(items, store()) } }
        } catch (error: Exception) {
            val text = (error as? TabletHttpException)?.message ?: CONNECTION_ERROR
            main.post { if (!destroyed && listing) status.text = text }
        } finally { main.post { refreshing = false } } }
    }
    private fun renderEpisodes(items: List<Episode>, storage: DownloadStore) {
        // Rebuild only when something changed: replacing a row under a finger loses that tap.
        val rows = project + "\n" + items.joinToString("\n") {
            "${it.id}|${it.title}|${it.status}|${it.percent}|${storage.local(project, it.id)?.length()}"
        }
        if (rows == renderedRows) { status.text = ""; return }
        renderedRows = rows
        // Keep the title/debug entry and settings button while replacing the rows.
        (root.getChildAt(0) as TextView).text = project
        while (root.childCount > 3) root.removeViewAt(3)
        status.text = ""
        items.forEach { episode ->
            val local = storage.local(project, episode.id)
            val row = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL; setPadding(0, 12, 0, 12) }
            row.addView(TextView(this).apply {
                text = "${episode.id}　${episode.title}"; textSize = 20f
                setOnClickListener { if (!busy) play(episode) }
            })
            val state = when {
                local != null -> "已下载 ${Formatter.formatFileSize(this, local.length())}"
                episode.status == "ready" -> "可以播放"
                episode.status == "generating" -> "生成中 ${episode.percent}%"
                else -> "电脑上没有预览视频"
            }
            row.addView(TextView(this).apply { text = state; setOnClickListener { if (!busy) play(episode) } })
            when {
                local != null -> button("删除", row) { work { storage.delete(project, episode.id); main.post { episodes() } } }
                episode.status == "ready" -> button("下载到平板", row) {
                    work {
                        val pc = requireNotNull(client)
                        var lastUpdate = 0L
                        VideoDownloader(pc).download(pc.videoPath(episode.id), storage.video(storage.selected.base, project, episode.id)) { done, total ->
                            val now = android.os.SystemClock.elapsedRealtime()
                            if (now - lastUpdate > 250) {
                                lastUpdate = now
                                main.post { if (!destroyed) status.text = "下载到平板 ${if (total == 0L) 100 else done * 100 / total}%" }
                            }
                        }
                        main.post { if (!destroyed) episodes() }
                    }
                }
                episode.status != "generating" -> button("生成", row) {
                    work { requireNotNull(client).generate(episode.id); main.post { if (!destroyed) episodes() } }
                }
            }
            root.addView(row)
        }
    }
    private fun play(episode: Episode) {
        val selectedProject = project
        work {
            val pc = requireNotNull(client)
            pc.openEpisode(episode.id)
            main.post { if (!destroyed) startActivity(Intent(this, WatchActivity::class.java)
                .putExtra("project", selectedProject).putExtra("episode", episode.id)) }
        }
    }
    private fun showSettings() {
        listing = false
        screen("设置")
        val storage = store()
        root.addView(TextView(this).apply { text = "预览视频存放位置"; textSize = 20f })
        storage.volumes.forEach { volume ->
            val name = if (volume.removable) "SD 卡" else "内部存储"
            button("${if (volume == storage.selected) "✓ " else ""}$name　剩余空间 ${Formatter.formatFileSize(this, volume.base.usableSpace)}") {
                if (volume != storage.selected) {
                    AlertDialog.Builder(this).setMessage("把已下载的 ${storage.count()} 集一起移过去吗？")
                        .setNegativeButton("取消", null).setPositiveButton("确定") { _, _ ->
                            work {
                                settings.moving = volume.base.absolutePath
                                storage.moveTo(volume)
                                settings.storage = volume.base.absolutePath; settings.moving = null
                                main.post { if (!destroyed) showSettings() }
                            }
                        }.show()
                }
            }
        }
        root.addView(TextView(this).apply { text = "卸载 App 会删掉已下载的视频" })
        root.addView(TextView(this).apply { text = "快进 / 快退秒数"; textSize = 20f })
        val skips = RadioGroup(this)
        listOf(5, 10).forEach { seconds -> skips.addView(RadioButton(this).apply {
            id = seconds; text = "$seconds 秒"; isChecked = settings.skipSeconds == seconds
        }) }
        skips.setOnCheckedChangeListener { _, value -> settings.skipSeconds = value }
        root.addView(skips)
        root.addView(TextView(this).apply { text = "已配对的电脑"; textSize = 20f })
        root.addView(TextView(this).apply { text = settings.address?.base })
        button("取消配对") { client?.close(); client = null; settings.unpair(); pairing() }
    }
    private val poll = object : Runnable {
        override fun run() {
            if (!active) return
            if (listing && !busy) refresh()
            main.postDelayed(this, 2000)
        }
    }
    override fun onStart() { super.onStart(); active = true; main.postDelayed(poll, 500) }
    override fun onStop() { active = false; main.removeCallbacks(poll); super.onStop() }
    @Deprecated("Activity back navigation")
    override fun onBackPressed() { navigateBack() }
    private fun navigateBack() { if (!listing && client != null) episodes() else finish() }
    override fun onDestroy() {
        destroyed = true; active = false; main.removeCallbacksAndMessages(null)
        client?.close(); io.shutdownNow(); super.onDestroy()
    }
    companion object {
        const val CONNECTION_ERROR = "连不上电脑：请确认电脑开着、DuoSub 已打开「平板连接」、两边在同一个 Wi-Fi"
    }
}
