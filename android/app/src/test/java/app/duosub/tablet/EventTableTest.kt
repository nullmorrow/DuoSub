package app.duosub.tablet

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class EventTableTest {
    private fun snapshot(): SubtitleSnapshot {
        val ass = requireNotNull(javaClass.getResource("/event-table.ass")).readText(Charsets.UTF_8)
        val owners = JSONObject()
        for (i in 0..11) {
            if (i == 4) continue
            owners.put(i.toString(), JSONObject().put("group", "g${i % 3}")
                .put("member", if (i == 2) "m0" else "m$i")
                .put("kind", if (i == 1) "ruby" else if (i == 3) "base" else "text")
                .put("lane", if (i % 2 == 0) "original" else "translation"))
        }
        return SubtitleSnapshot(7, false, ass, 1920, 1080, owners, emptyList())
    }

    @Test fun fixtureKeepsOwnershipOrderWhileNavigationUsesVisibleMainText() {
        val snapshot = snapshot()
        val table = snapshot.eventTable
        assertSame(table, snapshot.eventTable)
        assertEquals(mapOf("g0" to 1000L, "g1" to 2000L, "g2" to 1234L), groupTimes(snapshot))
        for (time in listOf(-1L, 0L, 999L, 1000L, 1234L, 1999L, 2000L, 2500L, 2999L, 3000L, 5000L, 62340L)) {
            assertEquals("time=$time", legacyShownSubtitle(snapshot, time), shownSubtitle(snapshot, time))
        }
        assertEquals(12, table.events.size)
        assertEquals("base", table.events[3].kind)
        assertEquals("translation", table.events[3].lane)
        assertEquals("漢😀\n字, comma", table.events[0].visibleText)
        assertFalse(table.events[3].dialogue)
        assertNull(table.events[4].member)
        // Filtering for visible navigation must not discard valid lowercase ASS Format fields.
        assertEquals("lowercase legacy", shownSubtitle(snapshot, 4000))
    }

    @Test fun tableIsDetachedFromMutableOwnershipJsonAndNullSnapshotIsEmpty() {
        val snapshot = snapshot()
        val times = groupTimes(snapshot).toMap()
        val shown = shownSubtitle(snapshot, 1000)
        snapshot.owners.getJSONObject("0").put("member", "changed").put("group", "changed")
        assertEquals(times, groupTimes(snapshot))
        assertEquals(shown, shownSubtitle(snapshot, 1000))
        assertEquals("", shownSubtitle(null, 1000))
        assertTrue(SubtitleSnapshot(1, true, null, 0, 0, JSONObject(), emptyList()).eventTable.events.isEmpty())
    }

    @Test fun emptyIdentityStringsRetainLegacyResults() {
        val snapshot = snapshot().copy(owners = JSONObject("""{"0":{"group":"","member":"","kind":"text"}}"""))
        assertEquals(mapOf("" to 1000L), groupTimes(snapshot))
        assertEquals(legacyShownSubtitle(snapshot, 1000), shownSubtitle(snapshot, 1000))
    }

    @Test fun repeatedTimesKeepDecimalTruncationAndInvalidValuesAcrossFormatChanges() {
        val ass = "[Events]\n" +
            "Dialogue: 0,0:00:00.99999999999999999,0:00:02.9999,A,,0,0,0,,first\n" +
            "Dialogue: 0,0:00:00.99999999999999999,0:00:02.9999,A,,0,0,0,,repeated\n" +
            "Format: Text, End, Start\n" +
            "Dialogue: reordered,0:00:02.9999,0:00:00.99999999999999999\n" +
            "Format: end, text, start\n" +
            "Dialogue: 0:00:04.0009,lowercase,0:00:02.9999\n" +
            "Dialogue: 0:00:04.0009,bad first,bad\n" +
            "Dialogue: 0:00:04.0009,bad repeated,bad\n" +
            "Format: End, Text\n" +
            "Dialogue: 0:00:04.0009,missing start\n" +
            "Format: Start, End, Text\n" +
            "Dialogue: 0:00:-0.9999,0:00:02.9999,negative fraction"
        val owners = JSONObject()
        for (i in 0..7) owners.put(i.toString(), JSONObject().put("group", "g$i")
            .put("member", "m$i").put("kind", "text"))
        val table = SubtitleSnapshot(8, false, ass, 1920, 1080, owners, emptyList()).eventTable
        assertEquals(listOf(999L, 999L, 999L, 2999L, null, null, null, -999L), table.events.map { it.startMs })
        assertEquals(listOf(2999L, 2999L, 2999L, 4000L, 4000L, 4000L, 4000L, 2999L), table.events.map { it.endMs })
        assertEquals(" reordered", table.events[2].visibleText)
        assertEquals("lowercase", table.events[3].visibleText)
        assertNull(table.events[6].visibleText)
        assertEquals((0..7).toList(), table.events.map { it.index })
        assertEquals((0..7).map { "m$it" }, table.events.map { it.member })
    }
}

private fun legacyVisibleSubtitleText(text: String): String = text.replace(Regex("\\{[^}]*}"), "")
    .replace("\\N", "\n").replace("\\n", " ").replace("\\h", " ")

/** Capture the main subtitle text at the last connected playback position for an offline Memo. */
private fun legacyShownSubtitle(snapshot: SubtitleSnapshot?, timeMs: Long): String {
    if (snapshot?.ass == null) return ""
    val texts = linkedMapOf<String, String>()
    var inEvents = false
    var index = 0
    var format = listOf("Layer", "Start", "End", "Style", "Name", "MarginL", "MarginR", "MarginV", "Effect", "Text")
    fun time(value: String): Long {
        val pieces = value.trim().split(':')
        return (pieces[0].toLong() * 3600 + pieces[1].toLong() * 60) * 1000 +
            (java.math.BigDecimal(pieces[2]) * java.math.BigDecimal(1000)).toLong()
    }
    for (raw in snapshot.ass.lineSequence()) {
        val line = raw.trim()
        if (line.startsWith("[")) inEvents = line.equals("[Events]", true)
        if (!inEvents) continue
        if (line.startsWith("Format:", true)) format = line.substringAfter(':').split(',').map { it.trim() }
        if (!line.startsWith("Dialogue:", true) && !line.startsWith("Comment:", true)) continue
        val owner = snapshot.owners.optJSONObject((index++).toString()) ?: continue
        if (!line.startsWith("Dialogue:", true) || owner.optString("kind") !in listOf("base", "text")) continue
        val parts = line.substringAfter(':').split(',', limit = format.size)
        runCatching {
            if (time(parts[format.indexOf("Start")]) <= timeMs && timeMs < time(parts[format.indexOf("End")])) {
                texts[owner.getString("member")] = legacyVisibleSubtitleText(parts[format.indexOf("Text")])
            }
        }
    }
    return texts.values.joinToString(" / ")
}
