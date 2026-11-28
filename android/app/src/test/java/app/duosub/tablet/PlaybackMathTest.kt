package app.duosub.tablet

import org.junit.Assert.*
import org.junit.Test

class PlaybackMathTest {
    @Test fun wideVideoOnTablet() {
        assertEquals(VideoRect(0f, 60f, 1920f, 1080f), letterbox(1920, 1200, 1920, 1080))
    }
    @Test fun pillarbox() {
        assertEquals(VideoRect(240f, 0f, 1440f, 1080f), letterbox(1920, 1080, 640, 480))
    }
    @Test fun anamorphic() {
        assertEquals(VideoRect(0f, 0f, 1920f, 1080f), letterbox(1920, 1080, 720, 576, 64f / 45f))
    }
    @Test fun invalidGeometry() { assertEquals(0f, letterbox(0, 100, 100, 100).width) }
    @Test fun timestampFloor() {
        assertEquals(41L, timestampToMs(41666))
        assertEquals(0L, timestampToMs(999))
        assertEquals(-1L, timestampToMs(-1))
        assertEquals(9_000_000_000L, timestampToMs(9_000_000_000_999L))
    }
    @Test fun windowExpiresAtBoundary() {
        val window = StatsWindow()
        window.add(0, 100.0); window.add(1, 2.0)
        assertEquals(2, window.summary(4999).count)
        assertEquals(1, window.summary(5000).count)
        assertEquals(2.0, window.summary(5000).maximum, 0.0)
        assertEquals(0, window.summary(5001).count)
    }
    @Test fun nearestRankPercentile() {
        val summary = summarize((1..20).map { it.toDouble() })
        assertEquals(10.5, summary.average, 0.0)
        assertEquals(19.0, summary.p95, 0.0)
        assertEquals(20.0, summary.maximum, 0.0)
        assertEquals(0, summarize(emptyList()).count)
    }
    @Test fun benchmarkStepsDoNotAccumulateRoundingError() {
        val range = BenchmarkRange(1000, 2000)
        assertEquals(1041L, range.timestampMs(1))
        assertEquals(1958L, range.timestampMs(23))
        assertEquals(2000L, range.timestampMs(24))
    }
    @Test(expected = IllegalArgumentException::class) fun invalidBenchmarkRange() { BenchmarkRange(10, 10) }
}
