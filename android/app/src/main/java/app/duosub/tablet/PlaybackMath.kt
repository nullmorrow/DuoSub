package app.duosub.tablet

import kotlin.math.ceil
import kotlin.math.min

data class VideoRect(val left: Float, val top: Float, val width: Float, val height: Float)

fun letterbox(width: Int, height: Int, videoWidth: Int, videoHeight: Int, pixelAspect: Float = 1f): VideoRect {
    if (width <= 0 || height <= 0 || videoWidth <= 0 || videoHeight <= 0 || pixelAspect <= 0f) {
        return VideoRect(0f, 0f, 0f, 0f)
    }
    val displayWidth = videoWidth * pixelAspect
    val scale = min(width / displayWidth, height.toFloat() / videoHeight)
    val w = displayWidth * scale
    val h = videoHeight * scale
    return VideoRect((width - w) / 2, (height - h) / 2, w, h)
}

// Floor also preserves negative timestamps around the start of a stream.
fun timestampToMs(timeUs: Long): Long = Math.floorDiv(timeUs, 1000L)

data class RenderSummary(val count: Int, val average: Double, val p95: Double, val maximum: Double)

fun summarize(values: List<Double>): RenderSummary {
    if (values.isEmpty()) return RenderSummary(0, 0.0, 0.0, 0.0)
    val sorted = values.sorted()
    return RenderSummary(values.size, values.average(), sorted[ceil(values.size * 0.95).toInt() - 1], sorted.last())
}

class StatsWindow(private val spanMs: Long = 5000) {
    private val samples = ArrayDeque<Pair<Long, Double>>()
    @Synchronized fun add(nowMs: Long, renderMs: Double) {
        samples.addLast(nowMs to renderMs)
        expire(nowMs)
    }
    @Synchronized fun summary(nowMs: Long): RenderSummary {
        expire(nowMs)
        return summarize(samples.map { it.second })
    }
    private fun expire(nowMs: Long) {
        while (samples.isNotEmpty() && samples.first().first <= nowMs - spanMs) samples.removeFirst()
    }
}

data class BenchmarkRange(val startMs: Long, val endMs: Long) {
    init { require(startMs >= 0 && endMs > startMs) }
    fun timestampMs(frame: Long): Long = startMs + frame * 1000L / 24L
}
