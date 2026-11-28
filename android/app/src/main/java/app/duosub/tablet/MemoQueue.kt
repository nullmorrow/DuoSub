package app.duosub.tablet

import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.security.MessageDigest
import java.time.Instant
import java.util.UUID

data class Memo(val id: String, val timeMs: Long, val gid: String?, val category: String?,
    val text: String, val shownText: String, val created: String) {
    fun json() = JSONObject().put("client_memo_id", id).put("t_ms", timeMs)
        .put("gid", gid ?: JSONObject.NULL).put("category", category ?: JSONObject.NULL)
        .put("text", text).put("shown_text", shownText).put("created", created)

    companion object {
        val categories = listOf("读音", "拆合", "语气词", "翻译", "时间", "其他")
        fun create(timeMs: Long, gid: String?, category: String?, text: String, shownText: String) =
            Memo(UUID.randomUUID().toString(), timeMs.coerceAtLeast(0), gid, category, text, shownText, Instant.now().toString())
        fun parse(json: JSONObject) = Memo(json.getString("client_memo_id"), json.getLong("t_ms"),
            if (json.isNull("gid")) null else json.getString("gid"),
            if (json.isNull("category")) null else json.getString("category"),
            json.getString("text"), json.getString("shown_text"), json.getString("created"))
    }
}

/** Only complete snapshots replace the durable queue. Failed writes leave the old file intact. */
class MemoQueue(private val file: File, private val replace: (File, File) -> Unit = { source, target ->
    Files.move(source.toPath(), target.toPath(), StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
}) {
    fun pending(): List<Memo> = synchronized(lock) { read() }
    fun add(memo: Memo) = synchronized(lock) {
        require(memo.category == null || memo.category in Memo.categories)
        require(memo.text.codePointCount(0, memo.text.length) <= 10000)
        require(memo.shownText.codePointCount(0, memo.shownText.length) <= 10000)
        val existing = read()
        if (existing.none { it.id == memo.id }) write(existing + memo)
    }

    /** A missing response or a partial acknowledgement retains all unacknowledged IDs. */
    fun flush(send: (JSONObject) -> JSONObject): Int {
        var delivered = 0
        // Two 10,000-code-point fields can consume 80 KB per Memo. Keep below the PC's 1 MiB body cap.
        for (batch in pending().chunked(10)) {
            val response = send(JSONObject().put("memos", JSONArray(batch.map { it.json() })))
            check(response.getBoolean("ok"))
            val acknowledged = mutableSetOf<String>()
            for (key in listOf("accepted", "duplicates")) {
                val ids = response.getJSONArray(key)
                for (i in 0 until ids.length()) acknowledged.add(ids.getString(i))
            }
            val sent = batch.map { it.id }.toSet()
            synchronized(lock) {
                val current = read()
                val remaining = current.filterNot { it.id in sent && it.id in acknowledged }
                val count = current.size - remaining.size
                if (count > 0) write(remaining)
                delivered += count
            }
        }
        return delivered
    }

    private fun read(): List<Memo> {
        if (!file.exists()) return emptyList()
        val items = JSONArray(file.readText(Charsets.UTF_8))
        return (0 until items.length()).map { Memo.parse(items.getJSONObject(it)) }
    }
    private fun write(items: List<Memo>) {
        check(file.parentFile!!.isDirectory || file.parentFile!!.mkdirs())
        val part = File(file.parentFile, file.name + ".part")
        FileOutputStream(part).use {
            it.write(JSONArray(items.map { memo -> memo.json() }).toString().toByteArray(Charsets.UTF_8))
            it.fd.sync()
        }
        replace(part, file)
    }

    companion object {
        private val lock = Any()
        fun forProject(root: File, address: String, token: String, project: String): MemoQueue {
            val identity = JSONArray(listOf(address, token, project)).toString()
            val key = MessageDigest.getInstance("SHA-256").digest(identity.toByteArray(Charsets.UTF_8))
                .joinToString("") { "%02x".format(it) }
            return MemoQueue(File(root, "tablet-memos/$key.json"))
        }
    }
}
