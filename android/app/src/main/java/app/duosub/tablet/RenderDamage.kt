package app.duosub.tablet

import java.io.File
import java.util.WeakHashMap

internal fun reuseSubtitleRenderer(present: Boolean, loaded: List<File>?, next: List<File>?): Boolean =
    present && loaded.orEmpty() == next.orEmpty()

/** Exclusive right/bottom, matching Android invalidation and native clipping. */
data class SubtitleRect(val left: Int, val top: Int, val right: Int, val bottom: Int) {
    val empty: Boolean get() = left >= right || top >= bottom
    fun union(other: SubtitleRect): SubtitleRect = when {
        empty -> other
        other.empty -> this
        else -> SubtitleRect(minOf(left, other.left), minOf(top, other.top),
            maxOf(right, other.right), maxOf(bottom, other.bottom))
    }
    companion object { val EMPTY = SubtitleRect(0, 0, 0, 0) }
}

/** Each swapped bitmap retains its own old pixels, including across unpublished frames. */
internal class RenderDamage<T : Any> {
    private val contents = WeakHashMap<T, SubtitleRect>()
    private var pending = SubtitleRect.EMPTY
    var hasPendingFrame = false
        private set
    fun previous(target: T): SubtitleRect = contents[target] ?: SubtitleRect.EMPTY
    fun rendered(target: T, current: SubtitleRect, changed: SubtitleRect) {
        contents[target] = current
        pending = pending.union(changed)
        hasPendingFrame = true
    }
    fun published(): SubtitleRect = pending.also {
        pending = SubtitleRect.EMPTY
        hasPendingFrame = false
    }
}
