package app.duosub.tablet

import org.json.JSONObject
import java.util.UUID
import java.security.MessageDigest

data class ScriptBox(val left: Float, val top: Float, val right: Float, val bottom: Float) {
    fun contains(x: Float, y: Float) = x >= left && x < right && y >= top && y < bottom
    fun screen(rect: VideoRect, width: Int, height: Int) = ScriptBox(
        rect.left + left * rect.width / width, rect.top + top * rect.height / height,
        rect.left + right * rect.width / width, rect.top + bottom * rect.height / height)
}
data class SubtitleHit(val group: String, val member: String, val box: ScriptBox, val character: Int? = null)

fun geometryHits(json: JSONObject, snapshot: SubtitleSnapshot): List<SubtitleHit> {
    if (json.getLong("revision") != snapshot.revision) return emptyList()
    val events = json.getJSONArray("events")
    return buildList {
        for (i in 0 until events.length()) {
            val event = events.getJSONObject(i)
            val owner = snapshot.owners.optJSONObject(event.getInt("event_index").toString()) ?: continue
            if (owner.optString("member") != event.getString("member")) continue
            addAll(geometryEventHits(event, owner.getString("group"), event.getString("member")))
        }
    }
}

private fun geometryEventHits(event: JSONObject, group: String, member: String): List<SubtitleHit> {
    fun box(a: org.json.JSONArray) = ScriptBox(a.getDouble(0).toFloat(), a.getDouble(1).toFloat(),
        a.getDouble(2).toFloat(), a.getDouble(3).toFloat())
    return buildList {
        val lines = event.getJSONArray("lines")
        for (i in 0 until lines.length()) add(SubtitleHit(group, member, box(lines.getJSONArray(i))))
        val characters = event.getJSONArray("characters")
        for (i in 0 until characters.length()) {
            val character = characters.getJSONObject(i)
            add(SubtitleHit(group, member, box(character.getJSONArray("box")), character.getInt("index")))
        }
    }
}

fun hitSubtitle(hits: List<SubtitleHit>, x: Float, y: Float, rect: VideoRect, width: Int, height: Int,
    character: Boolean = false): SubtitleHit? {
    if (rect.width <= 0 || rect.height <= 0 || width <= 0 || height <= 0) return null
    val sx = (x - rect.left) * width / rect.width
    val sy = (y - rect.top) * height / rect.height
    if (sx < 0 || sy < 0 || sx >= width || sy >= height) return null
    return hits.lastOrNull { (!character || it.character != null) && it.box.contains(sx, sy) }
}

enum class WatchGesture { SELECT, DESELECT_PLAY, TOGGLE, EDIT, BACKWARD, FORWARD, READING, NONE }
fun classifyGesture(taps: Int, longPress: Boolean, hit: Boolean, selected: Boolean, x: Float, width: Int): WatchGesture = when {
    longPress -> if (hit) WatchGesture.READING else WatchGesture.NONE
    taps == 2 && hit -> WatchGesture.EDIT
    taps == 2 && x < width * .2f -> WatchGesture.BACKWARD
    taps == 2 && x >= width * .8f -> WatchGesture.FORWARD
    taps == 2 -> WatchGesture.NONE
    hit -> WatchGesture.SELECT
    selected -> WatchGesture.DESELECT_PLAY
    else -> WatchGesture.TOGGLE
}

data class GroupMember(val id: String?, val lane: String, val text: String)
data class WatchGroup(val id: String, val members: List<GroupMember>, val previous: String?, val next: String?,
    val hidden: List<Pair<String, String>>, val confirmed: Boolean, val isHidden: Boolean) {
    companion object {
        fun parse(json: JSONObject): WatchGroup {
            val members = json.optJSONArray("members")
            val texts = json.getJSONObject("texts")
            val list = if (members != null) (0 until members.length()).map {
                val m = members.getJSONObject(it)
                GroupMember(m.getString("id"), m.getString("lane"), m.getString("text"))
            } else listOf("translation", "original").filter { texts.optString(it).isNotEmpty() }
                .map { GroupMember(null, it, texts.getString(it)) }
            val neighbours = json.getJSONObject("neighbours")
            fun neighbour(key: String) = if (neighbours.isNull(key)) null else neighbours.getString(key)
            val hidden = json.getJSONArray("hidden_fillers")
            return WatchGroup(json.getString("gid"), list, neighbour("previous"), neighbour("next"),
                (0 until hidden.length()).map { hidden.getJSONObject(it).let { h -> h.getString("id") to h.getString("text") } },
                json.getJSONObject("flags").optBoolean("confirmed"), json.getJSONObject("flags").optBoolean("hidden"))
        }
    }
}

object WatchOps {
    fun request(op: String, args: JSONObject = JSONObject(), id: String = UUID.randomUUID().toString()) =
        JSONObject().put("op", op).put("args", args).put("client_op_id", id)
    fun group(op: String, gid: String) = request(op, JSONObject().put("gid", gid))
    fun edit(gid: String, member: GroupMember, text: String) = request("edit_text",
        JSONObject().put("gid", gid).put("lane", member.lane).put("text", text).apply { member.id?.let { put("member", it) } })
    fun split(gid: String, jp: Int?, cn: Int?) = request("split", JSONObject().put("gid", gid).apply {
        jp?.let { put("jp_at", it) }; cn?.let { put("cn_at", it) }
    })
}

/** Android cursors are UTF-16; the PC uses visible Unicode code-point offsets. */
fun visibleCursor(text: String, cursor: Int): Int {
    var i = 0
    var count = 0
    val end = cursor.coerceIn(0, text.length)
    while (i < end) {
        if (text[i] == '{') {
            val close = text.indexOf('}', i)
            if (close >= 0) { if (close >= end) break; i = close + 1; continue }
        }
        if (text[i] == '\\' && i + 1 < end && text[i + 1] in "Nnh") {
            val kind = text[i + 1]
            i += 2
            if (kind == 'N') continue // PC VisibleText excludes hard line breaks.
        } else i += Character.charCount(text.codePointAt(i))
        count++
    }
    return count
}

fun groupTimes(snapshot: SubtitleSnapshot): Map<String, Long> = snapshot.eventTable.groupTimes

// Android's regex engine (ICU) rejects a bare closing brace that the desktop JVM accepts: escape both.
private val assOverrides = Regex("\\{[^}]*\\}")
private val drawingScale = Regex("[ \\t]*([-+]?\\d+(?:\\.\\d+)?)")

/** Only top-level drawing tags change mode; \pbo, \pos and tags inside \t(...) do not. */
private fun drawingModeAfter(block: String, initial: Boolean): Boolean {
    var drawing = initial
    var depth = 0
    for (i in block.indices) {
        when (block[i]) {
            '(' -> depth++
            ')' -> if (depth > 0) depth--
            '\\' -> if (depth == 0 && block.startsWith("p", i + 1) &&
                !block.startsWith("pbo", i + 1) && !block.startsWith("pos", i + 1)) {
                drawing = (drawingScale.matchAt(block, i + 2)?.groupValues?.get(1)?.toDoubleOrNull() ?: 0.0) > 0
            }
        }
    }
    return drawing
}

fun visibleSubtitleText(text: String): String = buildString {
    var cursor = 0
    var drawing = false
    for (block in assOverrides.findAll(text)) {
        if (!drawing) append(text, cursor, block.range.first)
        drawing = drawingModeAfter(block.value, drawing)
        cursor = block.range.last + 1
    }
    if (!drawing) append(text, cursor, text.length)
}.replace("\\N", "\n").replace("\\n", " ").replace("\\h", " ")

/** Capture main text at the last connected playback position for an offline Memo. */
fun shownSubtitle(snapshot: SubtitleSnapshot?, timeMs: Long): String =
    snapshot?.eventTable?.shownSubtitle(timeMs).orEmpty()

/** Event indices include comments and unowned events, matching the PC ownership map. */
data class SubtitleEvent(val index: Int, val startMs: Long?, val endMs: Long?,
    val group: String?, val member: String?, val kind: String, val lane: String,
    val dialogue: Boolean, val visibleText: String?) {
    fun active(timeMs: Long): Boolean = startMs != null && endMs != null && startMs <= timeMs && timeMs < endMs
}

/** Immutable after construction. Build with the snapshot on an IO worker before publishing to the UI. */
class EventTable private constructor(val revision: Long, val events: List<SubtitleEvent>) {
    val groupTimes: Map<String, Long> = buildMap {
        // Keep every event in the table for owner/geometry indices, but navigate only to text
        // that can appear. An earlier ruby/gloss event must not precede its group's main line.
        val eligible = events.filter { it.dialogue && !it.visibleText.isNullOrBlank() &&
            it.startMs != null && it.endMs != null && it.endMs > it.startMs }
        val mainGroups = eligible.filter { it.kind != "ruby" && it.kind != "gloss" }.mapNotNull { it.group }.toSet()
        for (event in eligible) {
            val group = event.group ?: continue
            val start = event.startMs ?: continue
            if (group in mainGroups && (event.kind == "ruby" || event.kind == "gloss")) continue
            put(group, minOf(get(group) ?: start, start))
        }
    }

    fun shownSubtitle(timeMs: Long): String {
        val texts = linkedMapOf<String, String>()
        for (event in events) {
            if (event.dialogue && (event.kind == "base" || event.kind == "text") && event.active(timeMs) &&
                event.member != null && event.visibleText != null) texts[event.member] = event.visibleText
        }
        return texts.values.joinToString(" / ")
    }

    companion object {
        fun parse(snapshot: SubtitleSnapshot): EventTable {
            val events = mutableListOf<SubtitleEvent>()
            var inEvents = false
            var format = listOf("Layer", "Start", "End", "Style", "Name", "MarginL", "MarginR", "MarginV", "Effect", "Text")
            var startField = 1
            var endField = 2
            var textField = 9
            // Many base/ruby events share timestamps. Cache failures too, only for this snapshot.
            val times = mutableMapOf<String?, Long?>()
            fun time(value: String?): Long? {
                if (times.containsKey(value)) return times[value]
                return parseTime(value).also { times[value] = it }
            }
            for (raw in snapshot.ass.orEmpty().lineSequence()) {
                val line = raw.trim()
                if (line.startsWith("[")) inEvents = line.equals("[Events]", true)
                if (!inEvents) continue
                if (line.startsWith("Format:", true)) {
                    format = line.substringAfter(':').split(',').map { it.trim() }
                    startField = format.indexOfFirst { it.equals("Start", true) }
                    endField = format.indexOfFirst { it.equals("End", true) }
                    textField = format.indexOfFirst { it.equals("Text", true) }
                }
                val dialogue = line.startsWith("Dialogue:", true)
                if (!dialogue && !line.startsWith("Comment:", true)) continue
                val index = events.size
                val owner = snapshot.owners.optJSONObject(index.toString())
                val parts = line.substringAfter(':').split(',', limit = format.size)
                // Preserve comments, drawings and malformed events in their original ownership order.
                val start = time(parts.getOrNull(startField))
                val end = time(parts.getOrNull(endField))
                val text = parts.getOrNull(textField)?.let(::visibleSubtitleText)
                events.add(SubtitleEvent(index, start, end, runCatching { owner?.getString("group") }.getOrNull(),
                    runCatching { owner?.getString("member") }.getOrNull(), owner?.optString("kind").orEmpty(),
                    owner?.optString("lane").orEmpty(), dialogue,
                    if (startField >= 0 && endField >= 0) text else null))
            }
            return EventTable(snapshot.revision, events.toList())
        }

        private fun parseTime(value: String?): Long? = runCatching {
            val pieces = requireNotNull(value).trim().split(':')
            require(pieces.size == 3)
            (pieces[0].toLong() * 3600 + pieces[1].toLong() * 60) * 1000 +
                (java.math.BigDecimal(pieces[2]) * java.math.BigDecimal(1000)).toLong()
        }.getOrNull()
    }
}

data class GeometryWindow(val startMs: Long, val spanMs: Long = 30000) {
    init { require(startMs >= 0 && spanMs in 0..60000 && startMs <= Long.MAX_VALUE - spanMs) }
    val endMs: Long get() = startMs + spanMs
}

/** Synchronizes IO publication and UI queries. Coverage includes both endpoints, like /v1/geometry. */
class GeometryStore(snapshot: SubtitleSnapshot) {
    private var table = snapshot.eventTable
    private val eventHits = mutableMapOf<Int, List<SubtitleHit>>()
    private var coverage = emptyList<LongRange>()

    @Synchronized fun replace(next: SubtitleSnapshot) {
        if (next.revision == table.revision) return
        table = next.eventTable
        eventHits.clear()
        coverage = emptyList()
    }

    /** Call only with a successful reply and the exact window requested; failures never establish coverage. */
    @Synchronized fun accept(json: JSONObject, window: GeometryWindow): Boolean {
        if (json.getLong("revision") != table.revision) return false
        val incoming = mutableMapOf<Int, List<SubtitleHit>>()
        val events = json.getJSONArray("events")
        for (i in 0 until events.length()) {
            val event = events.getJSONObject(i)
            val index = event.getInt("event_index")
            val entry = table.events.getOrNull(index) ?: continue
            if (entry.member != event.getString("member") || entry.group == null) continue
            incoming[index] = geometryEventHits(event, entry.group, requireNotNull(entry.member))
        }
        // Parse completely before publishing so a malformed reply cannot leave partial state.
        eventHits.putAll(incoming)
        val merged = mutableListOf<LongRange>()
        for (range in (coverage + listOf(window.startMs..window.endMs)).sortedBy { it.first }) {
            val last = merged.lastOrNull()
            if (last != null && (range.first <= last.last || range.first - last.last == 1L)) {
                merged[merged.lastIndex] = last.first..maxOf(last.last, range.last)
            } else merged.add(range)
        }
        coverage = merged
        return true
    }

    @Synchronized fun hits(timeMs: Long): List<SubtitleHit> = buildList {
        for (event in table.events) if (event.dialogue && event.active(timeMs)) {
            addAll(eventHits[event.index].orEmpty())
        }
    }

    @Synchronized fun isCovered(timeMs: Long): Boolean = coverage.any { timeMs in it }

    /** A seek outside coverage takes priority over extending any previously fetched window. */
    @Synchronized fun nextWindow(timeMs: Long): GeometryWindow? {
        val position = timeMs.coerceAtLeast(0)
        val range = coverage.firstOrNull { position in it }
        val start = if (range == null) position else {
            if (range.last - position >= 10000 || range.last == Long.MAX_VALUE) return null
            range.last
        }
        return GeometryWindow(start, minOf(30000, Long.MAX_VALUE - start))
    }
}

/** Unknown geometry docks above the video until the selected lines arrive. */
fun operationBarAtTop(boxes: List<ScriptBox>, videoHeight: Int): Boolean =
    boxes.isEmpty() || videoHeight <= 0 ||
        boxes.minOf { it.top } + boxes.maxOf { it.bottom } >= videoHeight

fun selectionCaption(members: List<GroupMember>): String = listOf("translation", "original").joinToString("　") { lane ->
    members.filter { it.lane == lane }.joinToString(" ") { visibleSubtitleText(it.text).replace('\n', ' ') }
}

fun EventTable.selectionMembers(gid: String): List<GroupMember> = events
    .filter { it.dialogue && it.group == gid && it.kind in listOf("base", "text") && it.visibleText != null }
    .distinctBy { it.member }
    .map { GroupMember(it.member, it.lane, requireNotNull(it.visibleText)) }

fun resumePosition(savedMs: Long, durationMs: Long): Long =
    if (savedMs >= 5000 && durationMs > savedMs && durationMs - savedMs >= 30000) savedMs else 0

/** Length prefixes isolate arbitrary IDs without exposing the pairing token in preference keys. */
fun playbackPreferenceKey(pc: String, token: String, project: String, episode: String): String {
    val identity = listOf(pc, token, project, episode).joinToString("") { "${it.length}:$it" }
    val hash = MessageDigest.getInstance("SHA-256").digest(identity.toByteArray(Charsets.UTF_8))
    return "playback-" + hash.joinToString("") { "%02x".format(it) }
}
