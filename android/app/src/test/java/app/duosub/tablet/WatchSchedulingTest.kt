package app.duosub.tablet

import java.io.IOException
import java.net.SocketTimeoutException
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class WatchSchedulingTest {
    @Test fun delayedBlankTapCannotDeselectAfterNextGroupButton() {
        val fence = GestureFence()
        val blankTapDown = 100L
        assertTrue(fence.accepts(blankTapDown))
        fence.controlAt(200) // navigation pauses and selects before onSingleTapConfirmed runs
        assertFalse(fence.accepts(blankTapDown))
        assertTrue(fence.accepts(301)) // a new intentional tap can still dismiss the selection
    }

    @Test fun staleGeometryReplyAndSameTickTapStayInvalidAfterSeekOrBack() {
        val fence = GestureFence()
        assertTrue(fence.accepts(0))
        fence.controlAt(400)
        assertFalse(fence.accepts(399))
        assertFalse(fence.accepts(400))
        fence.controlAt(350)
        assertFalse(fence.accepts(375))
        assertTrue(fence.accepts(401))
    }

    private fun store(): GeometryStore {
        val ass = "[Events]\nDialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,字"
        return GeometryStore(SubtitleSnapshot(4, false, ass, 1920, 1080,
            JSONObject("""{"0":{"member":"m1","group":"g1","kind":"text"}}"""), emptyList()))
    }

    private fun reply(events: String = "[]") = JSONObject("""{"revision":4,"events":$events}""")

    @Test fun onlyUncoveredTimesNeedNetwork() {
        val store = store()
        assertNull(localTapHits(null, 1000))
        assertNull(localTapHits(store, 1000))
        store.accept(reply(), GeometryWindow(1000, 1000))
        assertEquals(emptyList<SubtitleHit>(), localTapHits(store, 1000))
        assertEquals(emptyList<SubtitleHit>(), localTapHits(store, 2000))
        assertNull(localTapHits(store, 2001))
    }

    @Test fun coveredFrameUsesActiveLocalHitsAndBlankAfterEventEnd() {
        val store = store()
        store.accept(reply("""[{"event_index":0,"member":"m1","lines":[[10,20,30,40]],"characters":[]}]"""),
            GeometryWindow(0, 3000))
        assertTrue(requireNotNull(localTapHits(store, 999)).isEmpty())
        assertEquals("g1", requireNotNull(localTapHits(store, 1000)).single().group)
        assertTrue(requireNotNull(localTapHits(store, 2000)).isEmpty())
    }

    @Test fun staleReplyCannotMakeBlankTapLocal() {
        val store = store()
        assertFalse(store.accept(reply().put("revision", 3), GeometryWindow(1000, 0)))
        assertNull(localTapHits(store, 1000))
    }

    @Test fun newRevisionFetchesCurrentPositionBeforeWindow() {
        val store = store()
        assertEquals(GeometryWindow(1200, 0), prefetchWindow(store, 1200, true))
        store.accept(reply(), GeometryWindow(1200, 0))
        assertEquals(GeometryWindow(1200, 30000), prefetchWindow(store, 1200, false))
        assertEquals(GeometryWindow(0, 0), prefetchWindow(store, -1, true))
    }

    @Test fun prefetchStartsOnlyBelowTenSecondsRemaining() {
        val store = store()
        store.accept(reply(), GeometryWindow(0, 30000))
        assertNull(prefetchWindow(store, 20000, false))
        assertEquals(GeometryWindow(30000, 30000), prefetchWindow(store, 20001, false))
    }

    @Test fun seekPrioritizesNewPositionAndHandlesLongBoundary() {
        val store = store()
        store.accept(reply(), GeometryWindow(0, 30000))
        assertEquals(GeometryWindow(90000, 30000), prefetchWindow(store, 90000, false))
        assertEquals(GeometryWindow(Long.MAX_VALUE, 0), prefetchWindow(store, Long.MAX_VALUE, false))
    }

    @Test fun preparingAndBackendTimeoutRetryQuietlyAfterTwoSeconds() {
        for (code in listOf("preview_pending", "backend_timeout")) {
            val failure = subtitleFailure(TabletHttpException(409, code, ""))
            assertEquals(SubtitleFailure.QUIET_RETRY, failure)
            assertEquals(2000L, failure.retryDelayMs)
        }
    }

    @Test fun ioAndTransportTimeoutDisconnect() {
        for (error in listOf(IOException(), SocketTimeoutException()))
            assertEquals(SubtitleFailure.DISCONNECT, subtitleFailure(error))
    }

    @Test fun authenticationAndDisabledKeepExistingDisconnectPath() {
        for (status in listOf(401, 403, 503))
            assertEquals(SubtitleFailure.DISCONNECT, subtitleFailure(TabletHttpException(status, "", "")))
    }

    @Test fun otherHttpAndValidationErrorsReportAndRetryWithoutDisconnect() {
        for (error in listOf(TabletHttpException(500, "internal_error", ""), IllegalArgumentException())) {
            val failure = subtitleFailure(error)
            assertEquals(SubtitleFailure.REPORT_RETRY, failure)
            assertEquals(2000L, failure.retryDelayMs)
        }
    }
}
