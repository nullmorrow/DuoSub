package app.duosub.tablet

import java.io.File
import org.junit.Assert.*
import org.junit.Test

class RenderDamageTest {
    private val a = SubtitleRect(10, 20, 30, 40)
    private val b = SubtitleRect(50, 60, 70, 80)
    private val c = SubtitleRect(1, 2, 4, 8)

    @Test fun sameFontFilesInSameOrderReuseRenderer() {
        assertTrue(reuseSubtitleRenderer(true, listOf(File("a"), File("b")), listOf(File("a"), File("b"))))
        assertTrue(reuseSubtitleRenderer(true, null, emptyList()))
        assertFalse(reuseSubtitleRenderer(false, emptyList(), emptyList()))
    }
    @Test fun reorderedAddedRemovedOrReplacedFontsRebuildRenderer() {
        val fonts = listOf(File("a"), File("b"))
        for (next in listOf(fonts.reversed(), fonts + File("c"), fonts.take(1), listOf(File("a"), File("c"))))
            assertFalse(reuseSubtitleRenderer(true, fonts, next))
    }
    @Test fun eachBufferRemembersTheFrameItActuallyContains() {
        val damage = RenderDamage<Any>()
        val first = Any(); val second = Any()
        assertEquals(SubtitleRect.EMPTY, damage.previous(first))
        damage.rendered(first, a, a)
        damage.published()
        assertEquals(SubtitleRect.EMPTY, damage.previous(second))
        damage.rendered(second, b, a.union(b))
        damage.published()
        assertEquals(a, damage.previous(first))
        assertEquals(b, damage.previous(second))
        damage.rendered(first, c, b.union(c))
        assertEquals(c, damage.previous(first))
        assertEquals(b, damage.previous(second))
    }
    @Test fun repeatedRenderingIntoSameBufferUpdatesItsBounds() {
        val damage = RenderDamage<Any>(); val bitmap = Any()
        damage.rendered(bitmap, a, a)
        damage.rendered(bitmap, b, a.union(b))
        assertEquals(b, damage.previous(bitmap))
        assertEquals(a.union(b), damage.published())
    }
    @Test fun unpublishedFramesAccumulateDisplayDamage() {
        val damage = RenderDamage<Any>(); val bitmap = Any()
        damage.rendered(bitmap, a, a)
        damage.rendered(bitmap, b, a.union(b))
        damage.rendered(bitmap, c, b.union(c))
        assertEquals(a.union(b).union(c), damage.published())
        assertEquals(SubtitleRect.EMPTY, damage.published())
    }
    @Test fun emptyFrameRetainsDamageUntilPublishedAndClearsContent() {
        val damage = RenderDamage<Any>(); val bitmap = Any()
        damage.rendered(bitmap, a, a); damage.published()
        damage.rendered(bitmap, SubtitleRect.EMPTY, a)
        assertEquals(SubtitleRect.EMPTY, damage.previous(bitmap))
        assertEquals(a, damage.published())
        damage.rendered(bitmap, b, b)
        assertEquals(b, damage.published())
    }
    @Test fun damageShrinksAfterPublishingInsteadOfGrowingForever() {
        val damage = RenderDamage<Any>(); val bitmap = Any()
        damage.rendered(bitmap, a, a.union(b)); damage.published()
        damage.rendered(bitmap, c, a.union(c))
        assertEquals(a.union(c), damage.published())
    }
    @Test fun unchangedFrameStillNeedsPublicationAfterFrozenOrSupersededRender() {
        val damage = RenderDamage<Any>(); val bitmap = Any()
        assertFalse(damage.hasPendingFrame)
        damage.rendered(bitmap, SubtitleRect.EMPTY, SubtitleRect.EMPTY)
        assertTrue(damage.hasPendingFrame)
        assertEquals(SubtitleRect.EMPTY, damage.published())
        assertFalse(damage.hasPendingFrame)
        damage.rendered(bitmap, a, a)
        assertTrue(damage.hasPendingFrame)
        damage.published()
        assertFalse(damage.hasPendingFrame)
    }
    @Test fun emptyRectanglesAreUnionIdentity() {
        assertEquals(a, a.union(SubtitleRect.EMPTY))
        assertEquals(a, SubtitleRect.EMPTY.union(a))
        assertEquals(a, SubtitleRect(9, 9, 9, 20).union(a))
        assertEquals(SubtitleRect(10, 20, 70, 80), a.union(b))
    }
}
