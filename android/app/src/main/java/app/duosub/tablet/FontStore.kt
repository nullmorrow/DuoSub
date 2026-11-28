package app.duosub.tablet

import java.io.File
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import org.json.JSONObject

/**
 * Subtitle fonts kept in app storage (not the system-cleared cache), one file per content hash, plus the
 * last file received for each family. A family the PC cannot send right now (its font library is on an
 * offline network drive, say) is still drawn with the copy received earlier.
 */
class FontStore(val root: File) {
    private val index = File(root, "families.json")

    fun file(hash: String) = File(root, hash)

    /** A stored font is trusted when its size matches: every file was hash-checked when it arrived. */
    fun has(font: FontAsset): Boolean = file(font.hash).let { it.isFile && it.length() == font.size }

    /** Moves a verified download into place. */
    fun accept(font: FontAsset, download: File) {
        root.mkdirs()
        Files.move(download.toPath(), file(font.hash).toPath(), StandardCopyOption.REPLACE_EXISTING)
    }

    /**
     * Files to load for one snapshot: the fonts the PC sent, then remembered files for the families it
     * reported missing. Returns those files and the families still without any font.
     */
    fun select(fonts: List<FontAsset>, missing: List<String>): Pair<List<File>, List<String>> {
        root.mkdirs()
        val families = runCatching { JSONObject(index.readText(Charsets.UTF_8)) }.getOrDefault(JSONObject())
        fonts.forEach { font -> font.families.forEach { families.put(it.lowercase(), font.hash) } }
        val chosen = LinkedHashSet(fonts.map { it.hash })
        val still = mutableListOf<String>()
        for (family in missing) {
            val hash = families.optString(family.lowercase(), "")
            if (hash.isNotEmpty() && file(hash).isFile) chosen += hash else still += family
        }
        val temporary = File(root, "families.json.tmp")
        temporary.writeText(families.toString(), Charsets.UTF_8)
        Files.move(temporary.toPath(), index.toPath(), StandardCopyOption.REPLACE_EXISTING, StandardCopyOption.ATOMIC_MOVE)
        val keep = families.keys().asSequence().map { families.getString(it) }.toSet() + chosen
        root.listFiles()?.filter { it.isFile && it.name != index.name && it.name !in keep }?.forEach { it.delete() }
        return chosen.map(::file) to still
    }
}
