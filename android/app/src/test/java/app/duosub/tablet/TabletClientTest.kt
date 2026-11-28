package app.duosub.tablet

import com.sun.net.httpserver.HttpServer
import java.io.File
import java.net.InetAddress
import java.net.InetSocketAddress
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

class TabletClientTest {
    @get:Rule val temporary = TemporaryFolder()

    @Test fun storageDefaultsToSdAndRemembersInternal() {
        val internal = StorageVolume(File("internal"), false)
        val sd = StorageVolume(File("sd"), true)
        assertEquals(sd, selectStorage(listOf(internal, sd), null))
        assertEquals(internal, selectStorage(listOf(internal, sd), internal.base.absolutePath))
        assertEquals(internal, selectStorage(listOf(internal), sd.base.absolutePath))
    }

    @Test fun moveCopiesBeforeDeletingAndCanBeRepeated() {
        val internal = StorageVolume(temporary.newFolder("internal"), false)
        val sd = StorageVolume(temporary.newFolder("sd"), true)
        val store = DownloadStore(listOf(internal, sd), internal)
        val file = store.video(internal.base, "工程/../", "EP01")
        file.parentFile!!.mkdirs(); file.writeText("video", Charsets.UTF_8)
        File(file.path + ".json").writeText("{}", Charsets.UTF_8)
        store.moveTo(sd); store.moveTo(sd)
        assertFalse(file.exists())
        assertEquals("video", store.local("工程/../", "EP01")!!.readText(Charsets.UTF_8))
        assertEquals(1, store.count())
        store.delete("工程/../", "EP01")
        assertNull(store.local("工程/../", "EP01"))
    }

    @Test fun addressRejectsPublicAndCredentials() {
        assertFalse(PcAddress.isLan(InetAddress.getByName("8.8.8.8")))
        assertFalse(PcAddress.isLan(InetAddress.getByName("127.0.0.1")))
        assertTrue(PcAddress.isLan(InetAddress.getByName("192.168.1.20")))
        assertEquals("http://192.168.1.20:47321", PcAddress.parse("192.168.1.20").base)
        assertTrue(runCatching { PcAddress.parse("http://user@192.168.1.20") }.isFailure)
        assertTrue(runCatching { PcAddress.parse("https://192.168.1.20") }.isFailure)
    }

    @Test fun protocolExamples() {
        val state = TabletProtocol.state(JSONObject("""{"project_name":"Example","episode_id":"EP01","revision":12}"""))
        assertEquals("Example", state.project); assertEquals(12L, state.revision)
        val episodes = TabletProtocol.episodes(JSONObject("""{"episodes":[{"id":"EP01","title":"First","preview_video":{"status":"ready","size":919221460}},{"id":"EP02","title":"Second","preview_video":{"status":"generating","percent":42}},{"id":"EP03","title":"Third","preview_video":{"status":"none"}},{"id":"EP04","title":"Fourth","preview_video":{"status":"stale"}}]}"""))
        assertEquals(listOf("ready", "generating", "none", "stale"), episodes.map { it.status })
        assertEquals(919221460L, episodes[0].size); assertEquals(42, episodes[1].percent)
        val snapshot = TabletProtocol.subtitle(JSONObject("""{"revision":13,"unchanged":false,"ass":"[Script Info]\nPlayResX: 1920\nPlayResY: 1080\n...","playres":[1920,1080],"owners":{"0":{"member":"m1","group":"g1","lane":"original","kind":"text"}},"fonts":[{"family_names":["Example Sans","Example Sans Alternate"],"sha256":"<64 lowercase hex digits>","size":23000000,"file_name":"Example.otf"}]}"""))
        assertEquals(1920, snapshot.width); assertEquals("m1", snapshot.owners.getJSONObject("0").getString("member"))
        assertEquals(2, snapshot.fonts.single().families.size)
        assertTrue(TabletProtocol.subtitle(JSONObject("""{"revision":13,"unchanged":true}""")).unchanged)
        assertEquals(emptyList<String>(), snapshot.missingFonts)   // older PCs omit the field
        val missing = TabletProtocol.subtitle(JSONObject("""{"revision":14,"unchanged":false,"ass":"","playres":[1920,1080],"owners":{},"fonts":[],"missing_fonts":["Source Han Serif Heavy"]}"""))
        assertEquals(listOf("Source Han Serif Heavy"), missing.missingFonts)
    }

    @Test fun errorsAreChineseAndBusyStatesAreQuiet() {
        val pending = TabletHttpException(409, "preview_pending", "Fonts are being prepared")
        assertEquals(TabletErrors.PREPARING, pending.message); assertTrue(pending.transient)
        val busy = TabletHttpException(504, "backend_timeout", "GUI dispatch timed out")
        assertEquals("电脑正忙，稍后自动重试", busy.message); assertTrue(busy.transient)
        val closed = TabletHttpException(409, "invalid_operation", "Open an episode on the PC first")
        assertEquals("请先在电脑上打开这一集", closed.message); assertFalse(closed.transient)
        assertEquals("电脑返回错误（418）", TabletHttpException(418, "", "").message)
    }

    private fun serverTest(action: (TabletClient, MutableList<String>, HttpServer) -> Unit) {
        val server = HttpServer.create(InetSocketAddress("127.0.0.1", 0), 0)
        val requests = mutableListOf<String>()
        val bytes = "0123456789".toByteArray()
        server.createContext("/v1/video") { exchange ->
            try {
                assertEquals("Bearer example", exchange.requestHeaders.getFirst("Authorization"))
                val range = exchange.requestHeaders.getFirst("Range")
                requests.add("${exchange.requestMethod} ${range ?: "full"}")
                exchange.responseHeaders.set("ETag", "\"new\"")
                if (exchange.requestMethod == "HEAD") {
                    exchange.responseHeaders.set("Content-Length", bytes.size.toString())
                    exchange.sendResponseHeaders(200, -1)
                } else {
                    val start = if (range != null && exchange.requestHeaders.getFirst("If-Range") == "\"new\"")
                        range.removePrefix("bytes=").removeSuffix("-").toInt() else 0
                    if (start > 0) exchange.responseHeaders.set("Content-Range", "bytes $start-9/10")
                    exchange.sendResponseHeaders(if (start > 0) 206 else 200, (bytes.size - start).toLong())
                    exchange.responseBody.write(bytes, start, bytes.size - start)
                }
            } finally { exchange.close() }
        }
        server.start()
        try {
            TabletClient(PcAddress("http://127.0.0.1:${server.address.port}"), "example").use { action(it, requests, server) }
        } finally { server.stop(0) }
    }

    @Test fun partialDownloadResumesUsingRange() = serverTest { client, requests, _ ->
        val target = File(temporary.root, "episode.mp4")
        File(target.path + ".part").writeText("0123", Charsets.UTF_8)
        atomicText(File(target.path + ".json"), """{"etag":"\"new\"","size":10}""")
        VideoDownloader(client).download("/v1/video", target)
        assertEquals("0123456789", target.readText(Charsets.UTF_8))
        assertEquals(listOf("HEAD full", "GET bytes=4-"), requests)
        assertFalse(File(target.path + ".part").exists())
    }

    @Test fun etagChangeRestartsPartialDownload() = serverTest { client, requests, _ ->
        val target = File(temporary.root, "episode.mp4")
        File(target.path + ".part").writeText("xxxx", Charsets.UTF_8)
        atomicText(File(target.path + ".json"), """{"etag":"\"old\"","size":10}""")
        VideoDownloader(client).download("/v1/video", target)
        assertEquals("0123456789", target.readText(Charsets.UTF_8))
        assertEquals(listOf("HEAD full", "GET full"), requests)
    }

    @Test fun completePartialCanBePromotedAfterRestart() = serverTest { client, requests, _ ->
        val target = File(temporary.root, "episode.mp4")
        File(target.path + ".part").writeText("0123456789", Charsets.UTF_8)
        atomicText(File(target.path + ".json"), """{"etag":"\"new\"","size":10}""")
        VideoDownloader(client).download("/v1/video", target)
        assertEquals(10, target.length().toInt()); assertEquals(listOf("HEAD full"), requests)
    }

    @Test fun interruptedTransferRetainsPartAndCanResume() = serverTest { client, requests, _ ->
        val target = File(temporary.root, "episode.mp4")
        assertTrue(runCatching {
            VideoDownloader(client).download("/v1/video", target) { _, _ -> throw java.io.IOException("Interrupted") }
        }.isFailure)
        assertFalse(target.exists())
        assertTrue(File(target.path + ".part").isFile)
        VideoDownloader(client).download("/v1/video", target)
        assertEquals("0123456789", target.readText(Charsets.UTF_8))
        assertEquals(2, requests.count { it.startsWith("HEAD") })
    }

    @Test fun ifRangeFullResponseReplacesOldPartialBytes() = serverTest { client, _, server ->
        server.createContext("/v1/changed") { exchange ->
            try {
                if (exchange.requestMethod == "HEAD") {
                    exchange.responseHeaders.set("ETag", "\"before\"")
                    exchange.responseHeaders.set("Content-Length", "10")
                    exchange.sendResponseHeaders(200, -1)
                } else {
                    assertEquals("bytes=4-", exchange.requestHeaders.getFirst("Range"))
                    exchange.responseHeaders.set("ETag", "\"after\"")
                    exchange.sendResponseHeaders(200, 3)
                    exchange.responseBody.write("new".toByteArray())
                }
            } finally { exchange.close() }
        }
        val target = File(temporary.root, "episode.mp4")
        File(target.path + ".part").writeText("xxxx", Charsets.UTF_8)
        atomicText(File(target.path + ".json"), """{"etag":"\"before\"","size":10}""")
        VideoDownloader(client).download("/v1/changed", target)
        assertEquals("new", target.readText(Charsets.UTF_8))
        assertEquals("\"after\"", JSONObject(File(target.path + ".json").readText()).getString("etag"))
    }

    @Test fun wrongRangeCannotPublishVideo() = serverTest { client, _, server ->
        server.createContext("/v1/wrong") { exchange ->
            try {
                exchange.responseHeaders.set("ETag", "\"new\"")
                exchange.responseHeaders.set("Content-Length", "10")
                if (exchange.requestMethod == "HEAD") exchange.sendResponseHeaders(200, -1)
                else {
                    exchange.responseHeaders.set("Content-Range", "bytes 0-9/10")
                    exchange.sendResponseHeaders(206, 10)
                    exchange.responseBody.write("0123456789".toByteArray())
                }
            } finally { exchange.close() }
        }
        val target = File(temporary.root, "episode.mp4")
        File(target.path + ".part").writeText("0123", Charsets.UTF_8)
        atomicText(File(target.path + ".json"), """{"etag":"\"new\"","size":10}""")
        assertTrue(runCatching { VideoDownloader(client).download("/v1/wrong", target) }.isFailure)
        assertFalse(target.exists())
        assertEquals("0123", File(target.path + ".part").readText())
    }

    @Test fun redirectIsRejectedWithoutFollowing() = serverTest { client, _, server ->
        server.createContext("/v1/redirect") { exchange ->
            exchange.responseHeaders.set("Location", "http://192.168.1.2/")
            exchange.sendResponseHeaders(302, -1); exchange.close()
        }
        assertTrue(runCatching { client.json("/v1/redirect") }.isFailure)
    }
}
