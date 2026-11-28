package app.duosub.tablet

import org.json.JSONObject

data class PcState(val project: String, val episode: String?, val revision: Long)
data class Episode(val id: String, val title: String, val status: String, val size: Long, val percent: Int)
data class FontAsset(val hash: String, val size: Long, val families: List<String>)
data class SubtitleSnapshot(val revision: Long, val unchanged: Boolean, val ass: String?,
    val width: Int, val height: Int, val owners: JSONObject, val fonts: List<FontAsset>,
    val missingFonts: List<String> = emptyList()) {
    // Snapshot construction belongs to the IO worker, including this one-time ASS parse.
    private val parseStarted = System.nanoTime()
    val eventTable: EventTable = EventTable.parse(this)
    val parseMs: Long = (System.nanoTime() - parseStarted) / 1_000_000
}

object TabletProtocol {
    fun state(json: JSONObject) = PcState(json.getString("project_name"),
        if (json.isNull("episode_id")) null else json.getString("episode_id"), json.getLong("revision"))

    fun episodes(json: JSONObject): List<Episode> {
        val list = json.getJSONArray("episodes")
        return (0 until list.length()).map { index ->
            val episode = list.getJSONObject(index)
            val preview = episode.getJSONObject("preview_video")
            Episode(episode.getString("id"), episode.getString("title"), preview.getString("status"),
                preview.optLong("size", 0), preview.optInt("percent", 0).coerceIn(0, 100))
        }
    }

    fun subtitle(json: JSONObject): SubtitleSnapshot {
        val revision = json.getLong("revision")
        if (json.optBoolean("unchanged")) return SubtitleSnapshot(revision, true, null, 0, 0, JSONObject(), emptyList())
        val playres = json.getJSONArray("playres")
        val fonts = json.getJSONArray("fonts")
        return SubtitleSnapshot(revision, false, json.getString("ass"), playres.getInt(0), playres.getInt(1),
            json.getJSONObject("owners"), (0 until fonts.length()).map { index ->
                val font = fonts.getJSONObject(index)
                val names = font.getJSONArray("family_names")
                FontAsset(font.getString("sha256"), font.getLong("size"),
                    (0 until names.length()).map { names.getString(it) })
            }, json.optJSONArray("missing_fonts")?.let { list -> (0 until list.length()).map { list.getString(it) } }
                ?: emptyList())
    }
}
