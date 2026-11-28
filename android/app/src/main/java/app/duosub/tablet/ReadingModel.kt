package app.duosub.tablet

import org.json.JSONObject

data class ReadingRange(val a: Int, val b: Int, val candidates: List<String>) {
    companion object {
        fun parse(json: JSONObject): ReadingRange {
            val values = json.getJSONArray("candidates")
            return ReadingRange(json.getInt("a"), json.getInt("b"),
                (0 until values.length()).map { values.getString(it) })
        }
    }
}

object ReadingRequests {
    val scopes = listOf("only-here", "episode", "project")
    val scopeLabels = listOf("只改这里", "这一集都这样", "整个工程都这样")
    fun candidates(member: String, a: Int, b: Int): String {
        require(a >= 0 && b > a)
        return "/v1/readings/candidates?member=${TabletClient.component(member)}&a=$a&b=$b"
    }
    fun apply(member: String, range: ReadingRange, reading: String?, typed: Boolean, scope: Int): JSONObject {
        require(scope in scopes.indices)
        val args = JSONObject().put("member", member).put("a", range.a).put("b", range.b)
            .put("scope", scopes[scope])
        if (reading != null) args.put("reading", reading).put("typed", typed)
        return WatchOps.request(if (reading == null) "no_ruby" else "set_reading", args)
    }
}

data class ReadingWord(val member: String, val a: Int, val b: Int, val text: String, val reading: String?) {
    val label: String get() = "$text　${reading?.takeIf { it.isNotBlank() } ?: "（未标注）"}"
}

data class ReadingSentence(val text: String, val words: List<ReadingWord>) {
    companion object {
        fun parse(member: String, response: JSONObject): ReadingSentence {
            val scope = response.getJSONObject("scope")
            val text = scope.getString("text")
            val points = text.codePoints().toArray()
            val spans = scope.getJSONArray("spans")
            val words = buildList {
                for (i in 0 until spans.length()) {
                    val span = spans.getJSONObject(i)
                    val a = span.getInt("a"); val b = span.getInt("b")
                    require(a >= 0 && b > a && b <= points.size)
                    if ((a until b).none { Character.UnicodeScript.of(points[it]) == Character.UnicodeScript.HAN }) continue
                    // The PC also supplies analyzer suggestions for unannotated/hidden words. Only an
                    // annotation-backed reading is current; suggestions remain in the candidate popup.
                    add(ReadingWord(member, a, b, String(points, a, b - a),
                        if (span.isNull("ann") || span.isNull("reading")) null else span.getString("reading")))
                }
            }
            return ReadingSentence(text, words)
        }
    }
}

fun readingRangeText(text: String, a: Int, b: Int): String {
    val points = text.codePoints().toArray()
    val start = a.coerceIn(0, points.size)
    val end = b.coerceIn(start, points.size)
    return String(points, start, end - start)
}
