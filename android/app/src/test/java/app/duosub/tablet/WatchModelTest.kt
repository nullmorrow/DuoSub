package app.duosub.tablet

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class WatchModelTest {
    private fun snapshot(rev: Long = 4, ass: String = "") = SubtitleSnapshot(rev, false, ass, 1920, 1080,
        JSONObject("""{"0":{"member":"m1","group":"g1"}}"""), emptyList())
    private val hit = SubtitleHit("g1", "m1", ScriptBox(100f, 900f, 300f, 1000f))

    @Test fun letterboxMapsAndRejectsBlackBars() {
        val rect = letterbox(1920, 1200, 1920, 1080)
        assertEquals("g1", hitSubtitle(listOf(hit), 200f, 1010f, rect, 1920, 1080)?.group)
        assertNull(hitSubtitle(listOf(hit), 200f, 10f, rect, 1920, 1080))
        assertEquals(960f, hit.box.screen(rect, 1920, 1080).top, .001f)
    }
    @Test fun pillarboxAndNonSquarePixelsShareOverlayMath() {
        val rect = letterbox(2000, 1080, 1440, 1080, 4f / 3)
        assertEquals(40f, rect.left, .01f)
        assertNotNull(hitSubtitle(listOf(hit), 240f, 950f, rect, 1920, 1080))
        assertNull(hitSubtitle(listOf(hit), 20f, 950f, rect, 1920, 1080))
        assertNull(hitSubtitle(listOf(hit), 340f, 1000f, rect, 1920, 1080))
    }
    @Test fun invalidSizeAndHalfOpenEdgesDoNotHit() {
        assertNull(hitSubtitle(listOf(hit), 1f, 1f, VideoRect(0f, 0f, 0f, 0f), 1920, 1080))
        assertFalse(hit.box.contains(300f, 950f)); assertTrue(hit.box.contains(100f, 900f))
    }
    @Test fun geometryRequiresMatchingRevisionAndOwnership() {
        val json = JSONObject("""{"revision":4,"events":[{"event_index":0,"member":"m1","lines":[[100,900,300,1000]],"characters":[{"index":1,"box":[100,900,130,1000]}]}]}""")
        assertEquals(2, geometryHits(json, snapshot()).size)
        assertTrue(geometryHits(json, snapshot(5)).isEmpty())
        json.getJSONArray("events").getJSONObject(0).put("member", "other")
        assertTrue(geometryHits(json, snapshot()).isEmpty())
    }
    @Test fun longPressUsesCharacterRatherThanWholeLine() {
        val rect = VideoRect(0f, 0f, 1920f, 1080f)
        assertNull(hitSubtitle(listOf(hit), 200f, 950f, rect, 1920, 1080, true))
        assertEquals(2, hitSubtitle(listOf(hit.copy(character = 2)), 200f, 950f, rect, 1920, 1080, true)?.character)
    }
    @Test fun singleTapSelectionAndEmptyTap() {
        assertEquals(WatchGesture.SELECT, classifyGesture(1, false, true, false, 10f, 1000))
        assertEquals(WatchGesture.DESELECT_PLAY, classifyGesture(1, false, false, true, 10f, 1000))
        assertEquals(WatchGesture.TOGGLE, classifyGesture(1, false, false, false, 10f, 1000))
    }
    @Test fun doubleTapSubtitleTakesPrecedenceOverEdges() {
        assertEquals(WatchGesture.EDIT, classifyGesture(2, false, true, false, 10f, 1000))
        assertEquals(WatchGesture.BACKWARD, classifyGesture(2, false, false, false, 199f, 1000))
        assertEquals(WatchGesture.FORWARD, classifyGesture(2, false, false, false, 800f, 1000))
        assertEquals(WatchGesture.NONE, classifyGesture(2, false, false, false, 500f, 1000))
        assertEquals(WatchGesture.READING, classifyGesture(1, true, true, false, 500f, 1000))
    }
    @Test fun editsCarryMemberIdentityAndBothSplitCursors() {
        val edit = WatchOps.edit("g1", GroupMember("m2", "translation", "old"), "新字")
        assertEquals("m2", edit.getJSONObject("args").getString("member"))
        assertEquals("新字", edit.getJSONObject("args").getString("text"))
        val split = WatchOps.split("g1", 0, 3).getJSONObject("args")
        assertEquals(0, split.getInt("jp_at")); assertEquals(3, split.getInt("cn_at"))
        assertFalse(WatchOps.split("g1", null, 3).getJSONObject("args").has("jp_at"))
    }
    @Test fun undoAndBoundaryEnvelopesUseProtocolNamesAndUniqueIds() {
        assertEquals(0, WatchOps.request("undo").getJSONObject("args").length())
        for (op in listOf("merge", "merge_previous", "head_to_prev", "tail_to_next", "take_from_prev", "take_from_next", "hide_group", "confirm")) {
            val request = WatchOps.group(op, "g1")
            assertEquals(op, request.getString("op")); assertEquals("g1", request.getJSONObject("args").getString("gid"))
            assertNotEquals(request.getString("client_op_id"), WatchOps.group(op, "g1").getString("client_op_id"))
        }
    }
    @Test fun cursorCountsUnicodeAndSkipsAssTags() {
        val text = "{\\b1}字😀\\N次"
        assertEquals(0, visibleCursor(text, 3)); assertEquals(2, visibleCursor(text, 8))
        assertEquals(3, visibleCursor(text, text.length))
        assertEquals(3, visibleCursor("字\\h\\n", 5))
    }
    @Test fun multiMemberGroupPreservesIdentityAndHiddenFillers() {
        val group = WatchGroup.parse(JSONObject("""{"gid":"g1","texts":{},"members":[{"id":"m1","lane":"original","text":"一"},{"id":"m2","lane":"original","text":"二"}],"hidden_fillers":[{"id":"f1","text":"啊"}],"flags":{"confirmed":true},"neighbours":{"previous":null,"next":"g2"}}"""))
        assertEquals(listOf("m1", "m2"), group.members.map { it.id }); assertNull(group.previous)
        assertTrue(group.confirmed); assertEquals("f1", group.hidden.single().first)
    }
    @Test fun navigationUsesAssFormatAndOwnershipEventOrder() {
        val ass = "[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\nDialogue: 0,0:01:02.34,0:01:03.00,Default,,0,0,0,,Text, comma"
        assertEquals(62340L, groupTimes(snapshot(ass = ass))["g1"])
    }

    @Test fun visibleTextSkipsDrawingSegmentsAndKeepsTextAfterDrawingModeEnds() {
        assertEquals("", visibleSubtitleText("{\\an4\\p1\\bord6}m -15 4.5 b 0 4.5 0 0 -15 0"))
        assertEquals("看板\n本文", visibleSubtitleText("{\\p2}m 0 0 l 10 10{\\p0\\pos(30,40)}看板\\N本文"))
        assertEquals("前後", visibleSubtitleText("前{\\p1}m 0 0{\\pbo3\\pos(1,2)}l 5 5{\\p0}後"))
        assertEquals("文字", visibleSubtitleText("{\\pbo2\\pos(1,2)}文字"))
        assertEquals("文字", visibleSubtitleText("{\\t(0,500,\\p1)}文字"))
        assertEquals("", visibleSubtitleText("{\\p1}m 0 0{\\t(0,500,\\p0)}l 5 5"))
        assertEquals("文字", visibleSubtitleText("{\\p1\\p0}文字"))
        assertEquals("未閉じ{", visibleSubtitleText("未閉じ{"))
    }

    @Test fun navigationSkipsInvisibleEventsWithoutRenumberingOwners() {
        val rows = listOf(
            "Comment: 0,0:00:00.00,0:00:01.00,A,,0,0,0,,hidden",
            "Dialogue: 0,0:00:01.00,0:00:02.00,A,,0,0,0,,{\\p1}m 0 0 l 10 10",
            "Dialogue: 0,0:00:02.00,0:00:03.00,A,,0,0,0,,{\\an8} \\N\\h",
            "Dialogue: 0,0:00:03.00,0:00:04.00,A,,0,0,0,,{\\p1}m 0 0{\\p0}看板",
            "Dialogue: 0,0:00:04.00,0:00:05.00,A,,0,0,0,,{\\pos(10,20)}文字",
            "Dialogue: 0,0:00:05.00,bad,A,,0,0,0,,invalid end",
            "Dialogue: 0,0:00:06.00,0:00:06.00,A,,0,0,0,,zero duration",
            "Dialogue: 0,0:00:07.00,0:00:08.00,A,,0,0,0,,最後")
        val owners = JSONObject()
        rows.indices.forEach { i -> owners.put(i.toString(), JSONObject().put("group", "g$i")
            .put("member", "m$i").put("kind", "text")) }
        val snap = SubtitleSnapshot(4, false, "[Events]\n" + rows.joinToString("\n"), 1920, 1080, owners, emptyList())
        assertEquals(mapOf("g3" to 3000L, "g4" to 4000L, "g7" to 7000L), groupTimes(snap))
        assertEquals(rows.indices.toList(), snap.eventTable.events.map { it.index })
        assertEquals(rows.indices.map { "m$it" }, snap.eventTable.events.map { it.member })
        val store = GeometryStore(snap)
        assertTrue(store.accept(JSONObject("""{"revision":4,"events":[{"event_index":7,"member":"m7","lines":[[10,10,50,50]],"characters":[]}]}"""), GeometryWindow(7000, 0)))
        assertEquals("g7", store.hits(7000).single().group)
    }

    @Test fun navigationUsesMainTextStartInsteadOfEarlierAnnotationsOrDrawings() {
        val entries = listOf(
            Triple("0:00:00.20", "ruby", "よみ"), Triple("0:00:00.30", "gloss", "注"),
            Triple("0:00:00.40", "text", "{\\p1}m 0 0 l 10 10"),
            Triple("0:00:01.00", "base", "本文"), Triple("0:00:01.20", "text", "翻译"))
        val owners = JSONObject()
        val lines = entries.mapIndexed { i, (start, kind, text) ->
            owners.put(i.toString(), JSONObject().put("group", "g").put("member", "m$i").put("kind", kind))
            "Dialogue: 0,$start,0:00:03.00,A,,0,0,0,,$text"
        }
        val snap = SubtitleSnapshot(4, false, "[Events]\n" + lines.joinToString("\n"), 1920, 1080, owners, emptyList())
        assertEquals(1000L, groupTimes(snap)["g"])
        // A textual group whose ownership has no main-kind event still remains navigable.
        val annotationsOnly = snap.copy(ass = "[Events]\n" + lines.take(2).joinToString("\n"))
        assertEquals(200L, groupTimes(annotationsOnly)["g"])
    }
}
