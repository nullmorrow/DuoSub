package app.duosub.tablet

import java.io.Closeable

/** Font sets are large: release the old one before allocating its replacement. */
fun <T : Closeable> replaceFontRenderer(previous: T?, create: () -> T, load: (T) -> Unit): T {
    previous?.close()
    val next = create()
    try {
        load(next)
        return next
    } catch (error: Throwable) {
        next.close()
        throw error
    }
}
