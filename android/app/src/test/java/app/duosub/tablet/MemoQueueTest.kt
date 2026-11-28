package app.duosub.tablet

import java.io.File
import java.io.IOException
import java.nio.file.Files
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class MemoQueueTest {
    private fun file() = File(Files.createTempDirectory("s7-memos-").toFile(), "queue.json")
    private fun memo(text: String = "") = Memo.create(12345, "g1", "读音", text, "翻译 / 原声")
    private fun ack(accepted: List<String> = emptyList(), duplicates: List<String> = emptyList()) =
        JSONObject().put("ok", true).put("accepted", JSONArray(accepted)).put("duplicates", JSONArray(duplicates))

    @Test fun categoryOnlySurvivesRestartWithAllFieldsAndStableUuid() {
        val path = file(); val item = memo()
        MemoQueue(path).add(item)
        assertEquals(item, MemoQueue(path).pending().single())
        assertEquals(item.id, java.util.UUID.fromString(item.id).toString())
        assertEquals(12345, MemoQueue(path).pending().single().timeMs)
        MemoQueue(path).add(item)
        assertEquals(1, MemoQueue(path).pending().size)
    }
    @Test fun failureBeforeAtomicReplacePreservesPreviousQueue() {
        val path = file(); val original = memo("旧")
        MemoQueue(path).add(original)
        val failing = MemoQueue(path) { _, _ -> throw IOException("simulated interrupted replace") }
        assertTrue(runCatching { failing.add(memo("新")) }.isFailure)
        assertEquals(listOf(original), MemoQueue(path).pending())
        // A restart ignores the uncommitted .part, then overwrites it on the next write.
        MemoQueue(path).add(memo("重试"))
        assertEquals(2, MemoQueue(path).pending().size)
    }
    @Test fun lostResponseRetryUsesSameIdsAndDuplicateAckRemovesOnlyThen() {
        val path = file(); val item = memo(); val queue = MemoQueue(path); queue.add(item)
        val received = mutableSetOf<String>()
        assertTrue(runCatching { queue.flush { request ->
            received.add(request.getJSONArray("memos").getJSONObject(0).getString("client_memo_id"))
            throw IOException("response lost after server commit")
        } }.isFailure)
        assertEquals(listOf(item), MemoQueue(path).pending())
        assertEquals(1, MemoQueue(path).flush { request ->
            val id = request.getJSONArray("memos").getJSONObject(0).getString("client_memo_id")
            assertTrue(received.contains(id)); ack(duplicates = listOf(id))
        })
        assertTrue(MemoQueue(path).pending().isEmpty())
        assertEquals(0, queue.flush { fail("Empty queue must not send"); ack() })
    }
    @Test fun partialAcceptAndUnknownIdsRetainUnacknowledgedMemosAndConcurrentAddition() {
        val path = file(); val queue = MemoQueue(path)
        val a = memo("a"); val b = memo("b"); val c = memo("c")
        queue.add(a); queue.add(b)
        assertEquals(1, queue.flush { MemoQueue(path).add(c); ack(listOf(a.id, c.id, "unknown")) })
        assertEquals(listOf(b, c), MemoQueue(path).pending())
    }
    @Test fun failedAcknowledgementRewriteRetainsQueueForDuplicateRetry() {
        val path = file(); val item = memo(); MemoQueue(path).add(item)
        val queue = MemoQueue(path) { _, _ -> throw IOException("disk write failed") }
        assertTrue(runCatching { queue.flush { ack(listOf(item.id)) } }.isFailure)
        assertEquals(listOf(item), MemoQueue(path).pending())
        assertEquals(1, MemoQueue(path).flush { ack(duplicates = listOf(item.id)) })
    }
    @Test fun chunksAtServerLimitAndRejectsCorruptResponseWithoutDeleting() {
        val queue = MemoQueue(file())
        repeat(101) { queue.add(memo(it.toString())) }
        assertTrue(runCatching { queue.flush { JSONObject().put("ok", true) } }.isFailure)
        assertEquals(101, queue.pending().size)
        val sizes = mutableListOf<Int>()
        assertEquals(101, queue.flush { request ->
            val items = request.getJSONArray("memos"); sizes.add(items.length())
            ack((0 until items.length()).map { items.getJSONObject(it).getString("client_memo_id") })
        })
        assertEquals(List(10) { 10 } + 1, sizes)
    }
    @Test fun isolatesPairedPcAndProjectAndPreservesCorruptStorage() {
        val root = file().parentFile!!
        val queue = MemoQueue.forProject(root, "http://pc", "token", "project")
        queue.add(memo())
        assertTrue(MemoQueue.forProject(root, "http://pc", "token", "other").pending().isEmpty())
        assertTrue(MemoQueue.forProject(root, "http://pc", "other-token", "project").pending().isEmpty())
        val path = file(); path.writeText("truncated", Charsets.UTF_8)
        assertTrue(runCatching { MemoQueue(path).add(memo()) }.isFailure)
        assertEquals("truncated", path.readText(Charsets.UTF_8))
    }
    @Test fun textOnlyMemoAndServerTextLimitUseUnicodeCodePoints() {
        val queue = MemoQueue(file())
        val item = Memo.create(0, null, null, "😀".repeat(10000), "")
        queue.add(item)
        assertEquals(item, queue.pending().single())
        assertTrue(runCatching { queue.add(item.copy(id = "oversize", text = item.text + "字")) }.isFailure)
        assertEquals(1, queue.pending().size)
        repeat(10) { queue.add(Memo.create(0, null, null, item.text, item.text)) }
        assertEquals(11, queue.flush { request ->
            assertTrue(request.toString().toByteArray(Charsets.UTF_8).size <= 1024 * 1024)
            val items = request.getJSONArray("memos")
            ack((0 until items.length()).map { items.getJSONObject(it).getString("client_memo_id") })
        })
    }
}
