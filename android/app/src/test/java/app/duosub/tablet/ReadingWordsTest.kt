package app.duosub.tablet

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class ReadingWordsTest {
    private fun sentence(text: String, spans: String) = ReadingSentence.parse("m1",
        JSONObject().put("scope", JSONObject().put("text", text).put("spans", org.json.JSONArray(spans))))

    @Test fun wordRowsPreserveOrderRangesAndCurrentReading() {
        val result = sentence("漢字を読む", """[{"a":0,"b":2,"reading":"かんじ","ann":"ruby1"},
            {"a":2,"b":3,"reading":"を","ann":null},{"a":3,"b":5,"reading":"よむ","ann":"ruby2"}]""")
        assertEquals("漢字を読む", result.text)
        assertEquals(listOf("漢字　かんじ", "読む　よむ"), result.words.map { it.label })
        assertEquals(listOf(0 to 2, 3 to 5), result.words.map { it.a to it.b })
        assertTrue(result.words.all { it.member == "m1" })
    }
    @Test fun unannotatedNullMissingAndBlankReadingsUseDocumentedLabel() {
        val result = sentence("一二三", """[{"a":0,"b":1,"reading":null},
            {"a":1,"b":2},{"a":2,"b":3,"reading":""}]""")
        assertEquals(listOf("一　（未标注）", "二　（未标注）", "三　（未标注）"), result.words.map { it.label })
    }
    @Test fun analyzerSuggestionsWithoutAnnotationsAreNotCurrentReadings() {
        val result = sentence("野宿と野営", """[{"a":0,"b":2,"reading":"のじゅく","ann":null},
            {"a":2,"b":3,"reading":"と","ann":null},{"a":3,"b":5,"reading":"やえい"}]""")
        assertEquals(listOf("野宿　（未标注）", "野営　（未标注）"), result.words.map { it.label })
        assertTrue(result.words.all { it.reading == null })
    }
    @Test fun surrogatePairsUseCodePointsForWordAndRangeText() {
        val result = sentence("😀𠮷野へ", """[{"a":0,"b":1,"reading":null},
            {"a":1,"b":3,"reading":"よしの"},{"a":3,"b":4,"reading":"へ"}]""")
        assertEquals("𠮷野", result.words.single().text)
        assertEquals(1, result.words.single().a)
        assertEquals(3, result.words.single().b)
        assertEquals("𠮷野", readingRangeText(result.text, 1, 3))
        assertEquals("😀", readingRangeText(result.text, 0, 1))
    }
    @Test fun kanaPunctuationAndEmojiOnlySpansAreExcluded() {
        assertTrue(sentence("かな。😀", """[{"a":0,"b":2,"reading":"かな"},
            {"a":2,"b":3},{"a":3,"b":4}]""").words.isEmpty())
        assertTrue(sentence("", "[]").words.isEmpty())
    }
    @Test(expected = IllegalArgumentException::class) fun invalidSpanIsRejectedBeforePublication() {
        sentence("漢", """[{"a":0,"b":2}]""")
    }
    @Test fun refreshUsesNewReadingAndUpdatedWordBoundariesImmediately() {
        val before = sentence("漢字", """[{"a":0,"b":1},{"a":1,"b":2}]""")
        val after = sentence("漢字", """[{"a":0,"b":2,"reading":"かんじ","ann":"new"}]""")
        // After no_ruby the PC still offers the analyzer's reading, but there is no current annotation.
        val hidden = sentence("漢字", """[{"a":0,"b":2,"reading":"かんじ","ann":null}]""")
        assertEquals(2, before.words.size)
        assertEquals("漢字　かんじ", after.words.single().label)
        assertEquals("漢字　（未标注）", hidden.words.single().label)
    }
}
