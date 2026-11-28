package app.duosub.tablet

import java.io.File
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

class FontStoreTest {
    @get:Rule val temporary = TemporaryFolder()

    private fun font(store: FontStore, hash: String, vararg families: String): FontAsset {
        val download = File(temporary.root, "$hash.download").apply { writeText(hash) }
        val asset = FontAsset(hash, download.length(), families.toList())
        store.accept(asset, download)
        return asset
    }

    @Test fun missingFamilyUsesFontReceivedEarlier() {
        val store = FontStore(File(temporary.root, "fonts"))
        val heavy = font(store, "a".repeat(64), "Source Han Serif Heavy")
        val sans = font(store, "b".repeat(64), "Sans")
        assertTrue(store.has(heavy))
        assertEquals(listOf(store.file(heavy.hash), store.file(sans.hash)) to emptyList<String>(),
            store.select(listOf(heavy, sans), emptyList()))
        // Next time the PC's network drive is offline and it cannot send the heavy font.
        val (files, missing) = store.select(listOf(sans), listOf("source han serif heavy", "Never Seen"))
        assertEquals(listOf(store.file(sans.hash), store.file(heavy.hash)), files)
        assertEquals(listOf("Never Seen"), missing)
    }

    @Test fun replacedFontVersionIsRemoved() {
        val store = FontStore(File(temporary.root, "fonts"))
        val old = font(store, "c".repeat(64), "Title")
        store.select(listOf(old), emptyList())
        val new = font(store, "d".repeat(64), "Title")
        store.select(listOf(new), emptyList())
        assertFalse(store.file(old.hash).exists())
        assertTrue(store.has(new))
    }
}
