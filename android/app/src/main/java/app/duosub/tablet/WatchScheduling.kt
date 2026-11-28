package app.duosub.tablet

/** A delayed tap (or its network reply) cannot undo a later toolbar/seek/back action. */
class GestureFence {
    private var controlUptimeMs = Long.MIN_VALUE
    fun controlAt(uptimeMs: Long) { controlUptimeMs = maxOf(controlUptimeMs, uptimeMs) }
    fun accepts(downTimeMs: Long): Boolean = downTimeMs > controlUptimeMs
}

/** An empty list is a covered blank frame. Null alone permits a network fallback. */
fun localTapHits(store: GeometryStore?, timeMs: Long): List<SubtitleHit>? =
    if (store?.isCovered(timeMs) == true) store.hits(timeMs) else null

/** A new revision first fetches just the current frame before requesting a larger window. */
fun prefetchWindow(store: GeometryStore, timeMs: Long, currentOnly: Boolean): GeometryWindow? =
    if (currentOnly) GeometryWindow(timeMs.coerceAtLeast(0), 0) else store.nextWindow(timeMs)

enum class SubtitleFailure(val retryDelayMs: Long) {
    QUIET_RETRY(2000), DISCONNECT(0), REPORT_RETRY(2000)
}

/** Match the existing disconnect policy, including HTTP errors that leave playback connected. */
fun subtitleFailure(error: Exception): SubtitleFailure = when {
    error is TabletHttpException && error.transient -> SubtitleFailure.QUIET_RETRY
    error is java.io.IOException && (error !is TabletHttpException || error.status in listOf(401, 403, 503)) ->
        SubtitleFailure.DISCONNECT
    else -> SubtitleFailure.REPORT_RETRY
}
