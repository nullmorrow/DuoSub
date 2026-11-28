package app.duosub.tablet

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class WatchInteractionTest {
    @Test fun operationBarUsesGroupBoundsAndDefaultsToTop() {
        assertTrue(operationBarAtTop(emptyList(), 1080))
        assertTrue(operationBarAtTop(listOf(ScriptBox(0f, 800f, 300f, 950f)), 1080))
        assertFalse(operationBarAtTop(listOf(ScriptBox(0f, 20f, 300f, 100f)), 1080))
        assertTrue(operationBarAtTop(listOf(ScriptBox(0f, 500f, 300f, 580f)), 1080))
        assertFalse(operationBarAtTop(listOf(ScriptBox(0f, 100f, 300f, 200f),
            ScriptBox(0f, 300f, 300f, 400f)), 1080))
    }
    @Test fun captionOrdersLanesAndFlattensAssText() {
        val members = listOf(GroupMember("jp", "original", "{\\b1}原\\N声"),
            GroupMember("cn", "translation", "翻译"), GroupMember("cn2", "translation", "下一行"))
        assertEquals("翻译 下一行　原 声", selectionCaption(members))
        assertEquals("　原声", selectionCaption(listOf(GroupMember(null, "original", "原声"))))
    }
    @Test fun captionFallbackKeepsMainTextAndBothLanesWithoutRubyDuplicates() {
        val owners = JSONObject("""{"0":{"member":"jp","group":"g","lane":"original","kind":"base"},
            "1":{"member":"jp","group":"g","lane":"original","kind":"ruby"},
            "2":{"member":"cn","group":"g","lane":"translation","kind":"text"}}""")
        val ass = "[Events]\nDialogue: 0,0:00:01,0:00:02,A,,0,0,0,,原声\n" +
            "Dialogue: 0,0:00:01,0:00:02,A,,0,0,0,,よみ\n" +
            "Dialogue: 0,0:00:01,0:00:02,A,,0,0,0,,翻译"
        val snap = SubtitleSnapshot(1, false, ass, 1920, 1080, owners, emptyList())
        assertEquals("翻译　原声", selectionCaption(snap.eventTable.selectionMembers("g")))
        assertTrue(snap.eventTable.selectionMembers("missing").isEmpty())
    }
    @Test fun resumePositionHonoursExactStartAndEndBoundaries() {
        assertEquals(0L, resumePosition(4999, 100000))
        assertEquals(5000L, resumePosition(5000, 100000))
        assertEquals(70000L, resumePosition(70000, 100000))
        assertEquals(0L, resumePosition(70001, 100000))
        assertEquals(0L, resumePosition(-1, 100000))
        assertEquals(0L, resumePosition(100000, 100000))
        assertEquals(0L, resumePosition(100001, 100000))
        assertEquals(0L, resumePosition(5000, -1))
        assertEquals(0L, resumePosition(5000, 34000))
        assertEquals(Long.MAX_VALUE - 30000, resumePosition(Long.MAX_VALUE - 30000, Long.MAX_VALUE))
    }
    @Test fun preferenceKeysIsolatePcPairProjectEpisodeAndAmbiguousDelimiters() {
        val key = playbackPreferenceKey("pc", "secret", "project", "episode")
        assertEquals(key, playbackPreferenceKey("pc", "secret", "project", "episode"))
        assertFalse(key.contains("secret"))
        for (other in listOf(playbackPreferenceKey("pc2", "secret", "project", "episode"),
            playbackPreferenceKey("pc", "secret2", "project", "episode"),
            playbackPreferenceKey("pc", "secret", "project2", "episode"),
            playbackPreferenceKey("pc", "secret", "project", "episode2"))) assertNotEquals(key, other)
        assertNotEquals(playbackPreferenceKey("a", "b:c", "工程", "集"),
            playbackPreferenceKey("a:b", "c", "工程", "集"))
    }
}
