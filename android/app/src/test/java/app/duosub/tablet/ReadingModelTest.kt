package app.duosub.tablet

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class ReadingModelTest {
    @Test fun romajiIsSentVerbatimWithTypedHistoryFlagAndAllScopes() {
        for ((scope, name) in ReadingRequests.scopes.withIndex()) {
            val request = ReadingRequests.apply("m1", ReadingRange(2, 4, emptyList()), "kanji", true, scope)
            assertEquals("set_reading", request.getString("op"))
            val args = request.getJSONObject("args")
            assertEquals("kanji", args.getString("reading")); assertTrue(args.getBoolean("typed"))
            assertEquals(name, args.getString("scope")); assertEquals("m1", args.getString("member"))
            assertEquals(2, args.getInt("a")); assertEquals(4, args.getInt("b"))
        }
    }
    @Test fun candidatesAndNoRubyAndExpandedRanges() {
        val range = ReadingRange.parse(JSONObject("""{"a":0,"b":4,"candidates":["かんじ"]}"""))
        assertEquals(listOf("かんじ"), range.candidates)
        val picked = ReadingRequests.apply("m1", range, range.candidates.single(), false, 0)
        assertFalse(picked.getJSONObject("args").getBoolean("typed"))
        assertEquals(4, picked.getJSONObject("args").getInt("b"))
        assertEquals("only-here", picked.getJSONObject("args").getString("scope"))
        val hide = ReadingRequests.apply("m1", range, null, false, 0)
        assertEquals("no_ruby", hide.getString("op")); assertFalse(hide.getJSONObject("args").has("reading"))
        assertEquals("/v1/readings/candidates?member=m%20%26%2F&a=0&b=4", ReadingRequests.candidates("m &/", 0, 4))
    }
    @Test fun shownTextUsesActiveMainEventsAndUnicodeWithoutRubyOrTags() {
        val owners = JSONObject("""{"0":{"member":"m1","kind":"base"},"1":{"member":"m1","kind":"ruby"},"2":{"member":"m2","kind":"base"}}""")
        val ass = "[Events]\nDialogue: 0,0:00:01.00,0:00:02.00,A,,0,0,0,,{\\b1}漢😀\\N字\n" +
            "Dialogue: 0,0:00:01.00,0:00:02.00,A,,0,0,0,,かん\n" +
            "Dialogue: 0,0:00:02.00,0:00:03.00,A,,0,0,0,,次"
        val snapshot = SubtitleSnapshot(1, false, ass, 1920, 1080, owners, emptyList())
        assertEquals("漢😀\n字", shownSubtitle(snapshot, 1000))
        assertEquals("次", shownSubtitle(snapshot, 2000))
        assertEquals("", shownSubtitle(snapshot, 3000))
    }
}
