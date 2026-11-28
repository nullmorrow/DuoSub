package app.duosub.tablet

import android.graphics.Bitmap
import java.io.Closeable
import java.io.File

/** All methods, including close, belong to the dedicated subtitle thread. */
class SubtitleRenderer : Closeable {
    private val damage = RenderDamage<Bitmap>()
    private val regions = IntArray(8)
    private var handle = nativeCreate()
    fun loadAss(bytes: ByteArray) = nativeLoad(handle, bytes)
    fun invalidate() = nativeInvalidate(handle)
    fun loadFonts(files: List<File>) {
        files.forEach { nativeFont(handle, it.name, it.readBytes()) }
        nativeFontsReady(handle)
    }
    fun render(bitmap: Bitmap, timeMs: Long, videoWidth: Int, videoHeight: Int, pixelAspect: Double): Boolean {
        val previous = damage.previous(bitmap)
        regions[0] = previous.left; regions[1] = previous.top
        regions[2] = previous.right; regions[3] = previous.bottom
        // A frozen or superseded frame may have been rendered without being published.
        if (!nativeRender(handle, bitmap, timeMs, videoWidth, videoHeight, pixelAspect, regions))
            return damage.hasPendingFrame
        damage.rendered(bitmap, SubtitleRect(regions[4], regions[5], regions[6], regions[7]),
            SubtitleRect(regions[0], regions[1], regions[2], regions[3]))
        return true
    }
    fun publishedDamage(): SubtitleRect = damage.published()
    override fun close() {
        if (handle != 0L) { nativeRelease(handle); handle = 0L }
    }
    private external fun nativeCreate(): Long
    private external fun nativeFont(handle: Long, name: String, bytes: ByteArray)
    private external fun nativeFontsReady(handle: Long)
    private external fun nativeLoad(handle: Long, bytes: ByteArray)
    private external fun nativeRender(handle: Long, bitmap: Bitmap, timeMs: Long, width: Int, height: Int, aspect: Double, regions: IntArray): Boolean
    private external fun nativeRelease(handle: Long)
    private external fun nativeInvalidate(handle: Long)
    companion object { init { System.loadLibrary("duosub_ass") } }
}
