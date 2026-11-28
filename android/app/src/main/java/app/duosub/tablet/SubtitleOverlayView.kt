package app.duosub.tablet

import android.content.Context
import android.graphics.Bitmap
import android.graphics.Canvas
import android.view.View

class SubtitleOverlayView(context: Context) : View(context) {
    private val imageLock = Any()
    private var front: Bitmap? = null
    private var frontRevision: Long? = null
    private var drawnRevision: Long? = null
    init {
        // Software drawing consumes pixels inside imageLock. The render thread can
        // safely reuse the previous front after a swap, without GPU bitmap races.
        setLayerType(LAYER_TYPE_SOFTWARE, null)
    }
    fun publish(bitmap: Bitmap, dirty: SubtitleRect, revision: Long? = null): Bitmap? {
        val previous = synchronized(imageLock) {
            val old = front
            front = bitmap
            frontRevision = revision
            old
        }
        if (!dirty.empty) postInvalidateOnAnimation(dirty.left, dirty.top, dirty.right, dirty.bottom)
        return previous
    }
    fun clear() {
        synchronized(imageLock) { front = null }
        postInvalidateOnAnimation()
    }
    override fun onDraw(canvas: Canvas) {
        super.onDraw(canvas)
        synchronized(imageLock) { front?.let {
            canvas.drawBitmap(it, 0f, 0f, null)
            if (frontRevision != null && frontRevision != drawnRevision) {
                drawnRevision = frontRevision
                android.util.Log.i("DuoSub", "subtitle drawn revision=$drawnRevision")
            }
        } }
    }
}
