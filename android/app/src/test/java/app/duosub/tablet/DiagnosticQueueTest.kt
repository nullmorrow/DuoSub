package app.duosub.tablet

import java.io.Closeable
import java.io.IOException
import java.nio.file.Files
import org.junit.Assert.*
import org.junit.Test

class DiagnosticQueueTest {
    private fun root() = Files.createTempDirectory("tablet-diagnostics-").toFile()

    @Test fun formattingIncludesMetadataFramesAndBoundedOneLineMessages() {
        val error = IllegalArgumentException("first\nline " + "x".repeat(400), RuntimeException("inner cause"))
        error.stackTrace = arrayOf(StackTraceElement("Example", "method", "Example.kt", 12))
        val text = crashRecordText("0.34.2", "Tab A8", "11", "2026-11-10T00:00:00Z", "main", error)
        for (expected in listOf("0.34.2", "Tab A8", "11", "main", "IllegalArgumentException: first line x",
                "RuntimeException: inner cause", "Example.kt:12"))
            assertTrue(expected, text.contains(expected))
        assertFalse(text.contains("x".repeat(301)))
    }
    @Test fun rememberedExitNamesItsReasonAndTheReportingVersion() {
        val text = exitRecordText("0.34.3", "Tab A8", "14", "2026-11-10T03:19:30Z", 4, "crash", 100, 86806, 173312)
        for (expected in listOf("Reported by app: 0.34.3", "Reason: 4 CRASH", "Description: crash", "Importance: 100",
                "PSS: 86806", "RSS: 173312"))
            assertTrue(expected, text.contains(expected))
        assertEquals("LOW_MEMORY", exitReasonName(3)); assertEquals("CRASH_NATIVE", exitReasonName(5))
        assertEquals("ANR", exitReasonName(6)); assertEquals("OTHER", exitReasonName(13))
    }
    @Test fun truncationPreservesUtf8Characters() {
        val input = "界😀".repeat(20000)
        val text = diagnosticText(input)
        assertTrue(text.toByteArray(Charsets.UTF_8).size <= 32768)
        assertTrue(input.startsWith(text)); assertFalse(text.contains('\ufffd'))
        assertEquals("short", diagnosticText("short"))
    }
    @Test fun recordsSurviveRestartAndHistoricalIdsDeduplicate() {
        val root = root()
        DiagnosticQueue(root).add("堆栈", "2026-11-10T00:00:00Z", 123, "exit-123-4")
        val item = DiagnosticQueue(root).pending().single()
        assertEquals("exit-123-4", item.id); assertEquals("堆栈", item.text)
        assertEquals(123L, item.exitTimestamp)
        assertEquals("2026-11-10T00:00:00Z", item.created)
        DiagnosticQueue(root).add("new", id = "exit-123-4")
        assertEquals(1, DiagnosticQueue(root).pending().size)
        assertEquals(0L, DiagnosticQueue(root).lastReportedExit())
    }
    @Test fun lostResponseRetainsFilesAndAckDeletesOnlySentRecords() {
        val root = root(); val queue = DiagnosticQueue(root)
        queue.add("first", exitTimestamp = 123, id = "first")
        try { queue.flush { throw IOException("lost response") }; fail() } catch (_: IOException) { }
        assertEquals(1, DiagnosticQueue(root).pending().size)
        assertEquals(0L, queue.lastReportedExit())
        assertEquals(1, queue.flush { body ->
            val records = body.getJSONArray("records")
            assertEquals(1, records.length())
            assertEquals(setOf("kind", "created", "text"), records.getJSONObject(0).keys().asSequence().toSet())
            queue.add("during upload", id = "second")
        })
        assertEquals(listOf("second"), DiagnosticQueue(root).pending().map { it.id })
        assertEquals(123L, DiagnosticQueue(root).lastReportedExit())
    }
    @Test fun interruptedAtomicWritePreservesQueue() {
        val root = root(); DiagnosticQueue(root).add("old", id = "old")
        val broken = DiagnosticQueue(root) { _, _ -> throw IOException("replace failed") }
        try { broken.add("new", id = "new"); fail() } catch (_: IOException) { }
        assertEquals(listOf("old"), DiagnosticQueue(root).pending().map { it.id })
        DiagnosticQueue(root).add("new", id = "new")
        assertEquals(2, DiagnosticQueue(root).pending().size)
    }
    @Test fun acknowledgementWriteFailureRetainsFile() {
        val root = root(); DiagnosticQueue(root).add("exit", exitTimestamp = 123, id = "exit")
        val broken = DiagnosticQueue(root) { _, _ -> throw IOException("ack failed") }
        try { broken.flush { }; fail() } catch (_: IOException) { }
        assertEquals(1, DiagnosticQueue(root).pending().size)
    }
    @Test fun batchesMeetByteAndCountLimitsAndRetainFailedBatch() {
        val queue = DiagnosticQueue(root())
        repeat(17) { queue.add("界😀".repeat(10000), id = "record-$it") }
        var calls = 0
        try { queue.flush { body ->
            calls++
            val records = body.getJSONArray("records")
            assertTrue(records.length() in 1..8)
            val size = (0 until records.length()).sumOf { records.getJSONObject(it).getString("text").toByteArray(Charsets.UTF_8).size }
            assertTrue(size <= 256 * 1024)
            if (calls == 2) throw IOException("second batch failed")
        }; fail() } catch (_: IOException) { }
        assertEquals(9, queue.pending().size)
        assertEquals(9, queue.flush { }); assertTrue(queue.pending().isEmpty())
    }
    @Test fun recordIdCannotBecomeAPath() {
        try { DiagnosticQueue(root()).add("text", id = "../escape"); fail() } catch (_: IllegalArgumentException) { }
    }
    private class Renderer : Closeable {
        var closed = false
        override fun close() { closed = true }
    }
    @Test fun oldFontsCloseBeforeNewAllocation() {
        val old = Renderer()
        val replacement = replaceFontRenderer(old, { assertTrue(old.closed); Renderer() }) { assertFalse(it.closed) }
        assertFalse(replacement.closed); replacement.close()
    }
    @Test fun partialRendererClosesOnOutOfMemory() {
        val old = Renderer(); val partial = Renderer()
        try { replaceFontRenderer(old, { partial }) { throw OutOfMemoryError("font") }; fail() }
        catch (_: OutOfMemoryError) { }
        assertTrue(old.closed); assertTrue(partial.closed)
    }
}
