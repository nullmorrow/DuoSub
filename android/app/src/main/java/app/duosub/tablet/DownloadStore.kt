package app.duosub.tablet

import java.io.File
import java.io.IOException
import java.nio.file.Files
import java.nio.file.StandardCopyOption
import java.security.MessageDigest
import org.json.JSONObject

data class StorageVolume(val base: File, val removable: Boolean)

fun selectStorage(volumes: List<StorageVolume>, saved: String?): StorageVolume {
    require(volumes.isNotEmpty())
    return volumes.firstOrNull { it.base.absolutePath == saved }
        ?: volumes.firstOrNull { it.removable } ?: volumes.first()
}

fun atomicText(file: File, text: String) {
    file.parentFile!!.mkdirs()
    val pending = File(file.path + ".tmp")
    pending.outputStream().use { output -> output.write(text.toByteArray(Charsets.UTF_8)); output.fd.sync() }
    Files.move(pending.toPath(), file.toPath(), StandardCopyOption.REPLACE_EXISTING)
}

fun fileHash(file: File): String {
    val digest = MessageDigest.getInstance("SHA-256")
    file.inputStream().use { input ->
        val buffer = ByteArray(65536)
        while (true) {
            check(!Thread.currentThread().isInterrupted)
            val count = input.read(buffer)
            if (count < 0) break
            digest.update(buffer, 0, count)
        }
    }
    return digest.digest().joinToString("") { "%02x".format(it) }
}

class DownloadStore(val volumes: List<StorageVolume>, val selected: StorageVolume) {
    // Opaque project/episode names are encoded, so neither can escape the videos root.
    fun video(base: File, project: String, episode: String) =
        File(File(File(base, "videos"), safeName(project)), safeName(episode) + ".mp4")
    fun local(project: String, episode: String): File? =
        (listOf(selected) + volumes.filter { it != selected }).map { video(it.base, project, episode) }
            .firstOrNull { it.isFile }
    fun delete(project: String, episode: String) {
        volumes.forEach { volume ->
            val file = video(volume.base, project, episode)
            listOf(file, File(file.path + ".part"), File(file.path + ".json")).forEach {
                if (it.exists()) check(it.delete())
            }
        }
    }
    fun count(): Int = volumes.sumOf { volume ->
        File(volume.base, "videos").walkTopDown().count { it.isFile && it.extension == "mp4" }
    }

    /** Re-running after interruption is safe, including the rename-before-delete window. */
    fun moveTo(destination: StorageVolume) {
        volumes.filter { it != destination }.forEach { source ->
            val root = File(source.base, "videos")
            if (root.exists()) root.walkTopDown().filter { it.isFile && !it.name.endsWith(".moving") }.forEach { file ->
                check(!Thread.currentThread().isInterrupted)
                val target = File(File(destination.base, "videos"), file.relativeTo(root).path)
                target.parentFile!!.mkdirs()
                val moving = File(target.path + ".moving")
                file.inputStream().use { input -> moving.outputStream().use { output ->
                    val buffer = ByteArray(65536)
                    while (true) {
                        check(!Thread.currentThread().isInterrupted)
                        val count = input.read(buffer)
                        if (count < 0) break
                        output.write(buffer, 0, count)
                    }
                    output.fd.sync()
                } }
                check(file.length() == moving.length() && fileHash(file) == fileHash(moving))
                Files.move(moving.toPath(), target.toPath(), StandardCopyOption.REPLACE_EXISTING)
                check(file.delete())
            }
        }
    }
    companion object {
        private fun safeName(value: String) = TabletClient.component(value).replace(".", "%2E")
    }
}

/** No final filename is published until a response has a consistent ETag and exact size. */
class VideoDownloader(private val client: TabletClient, private val maximumSize: Long = Long.MAX_VALUE) {
    fun download(path: String, target: File, progress: (Long, Long) -> Unit = { _, _ -> }) {
        target.parentFile!!.mkdirs()
        val part = File(target.path + ".part")
        val sidecar = File(target.path + ".json")
        val metadata = client.open(path, "HEAD").use { reply ->
            require(reply.status == 200)
            Pair(requireNotNull(reply.header("ETag")), requireNotNull(reply.header("Content-Length")).toLong())
        }
        val (etag, size) = metadata
        require(size in 0..maximumSize)
        val saved = runCatching { JSONObject(sidecar.readText(Charsets.UTF_8)) }.getOrNull()
        val matches = saved?.optString("etag") == etag && saved.optLong("size", -1) == size
        if (target.isFile && matches && target.length() == size) return
        if (part.isFile && matches && part.length() == size) {
            Files.move(part.toPath(), target.toPath(), StandardCopyOption.REPLACE_EXISTING)
            return
        }
        var offset = if (matches && part.length() <= size) part.length() else 0L
        val headers = if (offset > 0) mapOf("Range" to "bytes=$offset-", "If-Range" to etag) else emptyMap()
        client.open(path, headers = headers).use { reply ->
            if (reply.status == 416 && offset == size && matches) {
                check(reply.header("ETag") == etag)
            } else {
                require(reply.status == 200 || reply.status == 206)
                val responseEtag = requireNotNull(reply.header("ETag"))
                val total = if (reply.status == 206) {
                    val range = Regex("bytes (\\d+)-(\\d+)/(\\d+)").matchEntire(reply.header("Content-Range") ?: "")
                        ?: throw IOException("Invalid Content-Range")
                    require(range.groupValues[1].toLong() == offset && responseEtag == etag)
                    require(range.groupValues[2].toLong() == size - 1 && range.groupValues[3].toLong() == size)
                    size
                } else {
                    offset = 0
                    requireNotNull(reply.header("Content-Length")).toLong()
                }
                require(total in 0..maximumSize)
                // Truncate before replacing metadata, so a crash cannot associate old bytes with a new ETag.
                if (offset == 0L) part.outputStream().use { it.fd.sync() }
                atomicText(sidecar, JSONObject().put("etag", responseEtag).put("size", total).toString())
                require(target.parentFile!!.usableSpace >= total - offset)
                reply.input().use { input -> java.io.FileOutputStream(part, offset > 0).use { output ->
                    val buffer = ByteArray(65536)
                    var received = offset
                    while (true) {
                        check(!Thread.currentThread().isInterrupted)
                        val count = input.read(buffer)
                        if (count < 0) break
                        received += count
                        require(received <= total)
                        output.write(buffer, 0, count)
                        progress(received, total)
                    }
                    output.fd.sync()
                    if (received != total) throw IOException("Incomplete video")
                } }
            }
        }
        Files.move(part.toPath(), target.toPath(), StandardCopyOption.REPLACE_EXISTING)
    }
}
