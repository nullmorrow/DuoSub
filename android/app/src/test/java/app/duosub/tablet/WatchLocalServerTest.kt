package app.duosub.tablet

import java.io.File
import java.util.concurrent.TimeUnit
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class WatchLocalServerTest {
    @Test fun realPcServerSelectEditSplitUndoAndDisconnect() {
        val fixture = File("../tests/watch_server_fixture.py").canonicalFile
        assertTrue(fixture.isFile)
        val process = ProcessBuilder(System.getenv("S7_PYTHON") ?: "python", "-B", "-u", fixture.path)
            .redirectError(ProcessBuilder.Redirect.INHERIT).start()
        try {
            val reader = process.inputStream.bufferedReader(Charsets.UTF_8)
            val start = System.nanoTime()
            while (!reader.ready() && process.isAlive && System.nanoTime() - start < 10_000_000_000L) Thread.sleep(20)
            assertTrue("PC fixture startup", reader.ready())
            val config = JSONObject(requireNotNull(reader.readLine()))
            val address = PcAddress(config.getString("base"))
            val token = TabletClient(address).use {
                it.json("/v1/pair", JSONObject().put("code", config.getString("code")).put("device_name", "S7 JVM"))
                    .getString("token")
            }
            TabletClient(address, token).use { client ->
                val original = client.subtitle()
                val group = WatchGroup.parse(client.json("/v1/groups/g1"))
                assertEquals("g1", group.id)
                assertEquals("original", group.members.single().text)
                val edit = client.json("/v1/ops", WatchOps.edit(group.id, group.members.single(), "修正"))
                assertEquals("g1", edit.getString("select"))
                val changed = client.subtitle(original.revision)
                assertTrue(changed.revision > original.revision); assertTrue(changed.ass!!.contains("修正"))
                assertEquals("修正", WatchGroup.parse(client.json("/v1/groups/g1")).members.single().text)
                client.json("/v1/ops", WatchOps.split(group.id, 1, 0))
                assertTrue(client.json("/v1/groups/g1").getBoolean("split"))
                client.json("/v1/ops", WatchOps.request("undo"))
                assertFalse(client.json("/v1/groups/g1").getBoolean("split"))
                client.json("/v1/ops", WatchOps.request("undo"))
                assertEquals("original", WatchGroup.parse(client.json("/v1/groups/g1")).members.single().text)
                assertTrue(client.subtitle(client.subtitle().revision).unchanged)
                val candidates = client.json(ReadingRequests.candidates("m1", 0, 1))
                assertEquals(listOf("げん"), ReadingRange.parse(candidates).candidates)
                val merged = ReadingRange.parse(candidates.getJSONObject("ranges").getJSONObject("next"))
                assertEquals(listOf("げんせい"), merged.candidates)
                client.json("/v1/ops", ReadingRequests.apply("m1", merged, "gensei", true, 1))
                assertEquals("gensei", client.json("/v1/groups/g1").getJSONObject("reading").getString("reading"))
                val queueFile = File(java.nio.file.Files.createTempDirectory("s7-e2e-memos-").toFile(), "memos.json")
                val queue = MemoQueue(queueFile)
                queue.add(Memo.create(1000, "g1", "读音", "", "元声"))
                assertTrue(runCatching { queue.flush {
                    client.json("/v1/memos", it)
                    throw java.io.IOException("simulate lost HTTP response after server accepted")
                } }.isFailure)
                assertEquals(1, MemoQueue(queueFile).pending().size)
                assertEquals(1, MemoQueue(queueFile).flush { request ->
                    client.json("/v1/memos", request).also { assertEquals(1, it.getJSONArray("duplicates").length()) }
                })
                assertEquals(1, client.json("/v1/groups/g1").getInt("memo_edits"))
                assertTrue(MemoQueue(queueFile).pending().isEmpty())
                queue.add(Memo.create(2000, null, null, "仅文字", "元声"))
                assertEquals(1, queue.flush { client.json("/v1/memos", it) })
                assertEquals(2, client.json("/v1/groups/g1").getInt("memo_edits"))
                assertTrue(runCatching { client.json("/v1/groups/missing/invalid") }.isFailure)
                process.outputStream.write(10); process.outputStream.flush()
                assertTrue(process.waitFor(5, TimeUnit.SECONDS)); assertEquals(0, process.exitValue())
                assertTrue(runCatching { client.state() }.isFailure)
            }
            reader.close()
        } finally {
            if (process.isAlive) {
                process.outputStream.close()
                if (!process.waitFor(5, TimeUnit.SECONDS)) { process.destroyForcibly(); process.waitFor(5, TimeUnit.SECONDS) }
            }
            process.inputStream.close(); process.outputStream.close(); process.errorStream.close()
        }
    }
}
