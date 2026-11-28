package app.duosub.tablet

import android.content.Context
import android.graphics.Canvas
import android.graphics.Paint
import android.view.View

/** Coordinates are local to the same rounded letterbox rectangle as the ASS view. */
class SelectionView(context: Context) : View(context) {
    var boxes: List<ScriptBox> = emptyList()
        set(value) { field = value; invalidate() }
    private val pen = Paint(Paint.ANTI_ALIAS_FLAG).apply {
        color = 0xff3ea6ff.toInt(); style = Paint.Style.STROKE; strokeWidth = 2 * resources.displayMetrics.density
    }
    private val fill = Paint().apply { color = 0x403ea6ff }
    override fun onDraw(canvas: Canvas) {
        super.onDraw(canvas)
        boxes.forEach {
            canvas.drawRect(it.left, it.top, it.right, it.bottom, fill)
            canvas.drawRect(it.left, it.top, it.right, it.bottom, pen)
        }
    }
}
