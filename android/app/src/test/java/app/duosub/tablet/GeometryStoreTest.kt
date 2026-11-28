package app.duosub.tablet

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class GeometryStoreTest {
    private fun snapshot(revision: Long = 4) = SubtitleSnapshot(revision, false,
        "[Events]\nDialogue: 0,0:00:01.00,0:00:02.00,A,,0,0,0,,first\n" +
            "Comment: 0,0:00:01.00,0:00:02.00,A,,0,0,0,,comment\n" +
            "Dialogue: 0,0:00:02.00,0:00:03.00,A,,0,0,0,,next",
        1920, 1080, JSONObject("""{"0":{"group":"g1","member":"m1"},"1":{"group":"g2","member":"m2"},"2":{"group":"g3","member":"m3"}}"""), emptyList())

    private fun reply(revision: Long = 4) = JSONObject("""{"revision":$revision,"events":[
        {"event_index":2,"member":"m3","lines":[[10,10,50,50]],"characters":[]},
        {"event_index":0,"member":"m1","lines":[[10,10,50,50]],"characters":[{"index":2,"box":[10,10,20,20]}]},
        {"event_index":1,"member":"m2","lines":[[10,10,50,50]],"characters":[]}]}
        """)

    @Test fun hitsUseEventTimesAndAssOrderAndRemainCompatibleWithHitSubtitle() {
        val store = GeometryStore(snapshot())
        assertTrue(store.accept(reply(), GeometryWindow(0)))
        assertTrue(store.hits(999).isEmpty())
        assertEquals(listOf("m1", "m1"), store.hits(1000).map { it.member })
        assertEquals(2, hitSubtitle(store.hits(1999), 15f, 15f,
            VideoRect(0f, 0f, 1920f, 1080f), 1920, 1080, true)?.character)
        assertEquals("m3", store.hits(2000).single().member)
        assertTrue(store.hits(3000).isEmpty())
    }

    @Test fun prefetchThresholdCoverageMergingAndSeekPriority() {
        val store = GeometryStore(snapshot())
        val empty = JSONObject("""{"revision":4,"events":[]}""")
        assertEquals(GeometryWindow(0), store.nextWindow(-1))
        assertFalse(store.isCovered(0))
        store.accept(empty, GeometryWindow(0))
        assertTrue(store.isCovered(0)); assertTrue(store.isCovered(30000))
        assertFalse(store.isCovered(30001))
        assertNull(store.nextWindow(20000))
        assertEquals(GeometryWindow(30000), store.nextWindow(20001))
        store.accept(empty, GeometryWindow(30000))
        assertNull(store.nextWindow(20001))
        store.accept(empty, GeometryWindow(90000))
        assertEquals(GeometryWindow(70000), store.nextWindow(70000))
        store.accept(empty, GeometryWindow(60000))
        assertNull(store.nextWindow(70000))
        store.accept(empty, GeometryWindow(150000, 0))
        assertTrue(store.isCovered(150000)); assertFalse(store.isCovered(150001))
        assertEquals(GeometryWindow(150000), store.nextWindow(150000))
    }

    @Test fun revisionReplacementClearsEverythingAndRejectsLateReplies() {
        val store = GeometryStore(snapshot())
        store.accept(reply(), GeometryWindow(0))
        store.replace(snapshot())
        assertTrue(store.isCovered(1000))
        store.replace(snapshot(5))
        assertFalse(store.isCovered(1000)); assertTrue(store.hits(1000).isEmpty())
        assertFalse(store.accept(reply(), GeometryWindow(0)))
        assertFalse(store.isCovered(0))
        assertTrue(store.accept(reply(5), GeometryWindow(0)))
    }

    @Test fun malformedReplyDoesNotPublishPartialCoverageOrHits() {
        val store = GeometryStore(snapshot())
        val broken = reply()
        broken.getJSONArray("events").getJSONObject(1).remove("lines")
        assertTrue(runCatching { store.accept(broken, GeometryWindow(0)) }.isFailure)
        assertFalse(store.isCovered(0)); assertTrue(store.hits(2000).isEmpty())
        val wrong = reply()
        wrong.getJSONArray("events").getJSONObject(1).put("member", "other")
        store.accept(wrong, GeometryWindow(0))
        assertTrue(store.hits(1000).isEmpty())
    }

    @Test fun windowsValidateBoundsAndAvoidOverflow() {
        val store = GeometryStore(snapshot())
        assertEquals(GeometryWindow(Long.MAX_VALUE, 0), store.nextWindow(Long.MAX_VALUE))
        assertTrue(runCatching { GeometryWindow(-1) }.isFailure)
        assertTrue(runCatching { GeometryWindow(0, 60001) }.isFailure)
        assertTrue(runCatching { GeometryWindow(Long.MAX_VALUE, 1) }.isFailure)
    }
}
