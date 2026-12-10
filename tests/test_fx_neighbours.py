"""Karaoke effects keep clear of the lyric lines before and after them in the same place."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from subkit.ass.document import AssDocument, Event, Style
from subkit.core import karaoke as kara
from subkit.core.export import ExportOptions, _song_neighbours, build_ass
from subkit.karaoke_fx import FxContext, get_effect
from subkit.model.document import Document, Group, Member, Run
from subkit_app.views.karaoke_fx_panel import CHOICE_LABELS


def song(*lines):
    """lines: (start, end, preset, params, style); every line is its own song group in the original lane."""
    doc = Document("NB")
    for i, (start, end, preset, params, style) in enumerate(lines):
        member = Member(f"m{i}", f"g{i}", "ja", "original", "song", start, end, style=style,
                        runs=[Run("HH", ins=f"i{i}", b=2)])
        doc.groups.append(Group(member.group, "song", [member.id]))
        doc.members[member.id] = member
        beats = kara.derive(doc, member)
        step = (end - start) // len(beats)
        for j, beat in enumerate(beats):
            beat.t0, beat.t1, beat.by = start + j * step, start + (j + 1) * step, "manual"
        doc.karaoke[f"k{i}"] = kara.beats_to_track(member, beats, effect={"preset": preset, "params": params})
    template = AssDocument()
    base = Style.new("Default", Fontname="Arial", Fontsize="60", Outline="1", Shadow="0",
                     PrimaryColour="&H00FFFFFF", SecondaryColour="&H000000FF", Alignment="2", MarginV="40")
    template.styles = [base, base.copy("Other")]
    return doc, template


def line(start, end, preset="glow", style="Default", **params):
    return start, end, preset, params, style


class Export(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="fxnb-", dir=os.environ.get("TEMP"))
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)

    def export(self, *lines):
        doc, template = song(*lines)
        return build_ass(doc, {}, template, self.path, ExportOptions(playres=(960, 540)),
                         measure_cache=self.path / "measure.sqlite3")

    def spans(self, *lines):
        """Centiseconds each line's events cover, keyed by member."""
        ass, report = self.export(*lines)
        spans = {}
        for event, owner in zip(ass.events, report.owners):
            if event.kind == "Dialogue":
                a, z = spans.get(owner["member"], (event.start, event.end))
                spans[owner["member"]] = (min(a, event.start), max(z, event.end))
        return spans, ass, report

    def test_touching_lines_hand_over_without_lead_in(self):
        spans, _, _ = self.spans(line(1000, 2000), line(2000, 3000))
        self.assertEqual(spans, {"m0": (70, 200), "m1": (200, 300)})
        spans, _, _ = self.spans(line(1000, 2000, neighbours="overlap"), line(2000, 3000, neighbours="overlap"))
        self.assertEqual(spans, {"m0": (70, 200), "m1": (170, 300)})

    def test_short_source_overlap_is_cut_like_plain_lines(self):
        spans, _, _ = self.spans(line(1000, 2300), line(2000, 3000))
        self.assertEqual(spans, {"m0": (70, 200), "m1": (200, 300)})
        plain, _, _ = self.spans(line(1000, 2300, "kf"), line(2000, 3000, "kf"))
        self.assertEqual(plain, {"m0": (100, 200), "m1": (200, 300)})
        spans, _, _ = self.spans(line(1000, 2300, neighbours="overlap"), line(2000, 3000, neighbours="overlap"))
        self.assertEqual(spans, {"m0": (70, 230), "m1": (170, 300)})

    def test_long_overlap_is_simultaneous_lyrics(self):
        spans, _, _ = self.spans(line(1000, 3500), line(2000, 4000))
        self.assertEqual(spans, {"m0": (70, 350), "m1": (170, 400)})

    def test_lead_in_uses_only_the_free_gap(self):
        spans, _, _ = self.spans(line(1000, 2000), line(2100, 3000))
        self.assertEqual(spans["m1"], (200, 300))
        spans, _, _ = self.spans(line(1000, 2000), line(3000, 4000))
        self.assertEqual(spans["m1"], (270, 400))

    def test_keep_after_stops_at_the_next_line(self):
        spans, _, _ = self.spans(line(1000, 2000, keep_after_ms=800), line(2500, 3500))
        self.assertEqual(spans, {"m0": (70, 250), "m1": (250, 350)})

    def test_plain_line_before_an_effect_line(self):
        spans, _, _ = self.spans(line(1000, 2300, "kf"), line(2000, 3000))
        self.assertEqual(spans, {"m0": (100, 200), "m1": (200, 300)})
        spans, _, _ = self.spans(line(1000, 2300, "kf"), line(2000, 3000, neighbours="overlap"))
        self.assertEqual(spans, {"m0": (100, 230), "m1": (170, 300)})

    def test_effect_line_before_a_plain_line(self):
        spans, _, _ = self.spans(line(1000, 2300), line(2000, 3000, "kf"))
        self.assertEqual(spans, {"m0": (70, 200), "m1": (200, 300)})

    def test_another_style_is_another_place(self):
        spans, _, _ = self.spans(line(1000, 2300), line(2000, 3000, style="Other"))
        self.assertEqual(spans, {"m0": (70, 230), "m1": (170, 300)})

    def test_fades_fit_the_shortened_line(self):
        _, ass, report = self.spans(line(1000, 2300, "fade"), line(2000, 3000, "fade"))
        first = [e for e, o in zip(ass.events, report.owners) if o["member"] == "m0"]
        self.assertTrue(first)
        self.assertTrue(all(e.end <= 200 for e in first))
        for event in first:
            fade = event.text.split("\\fad(", 1)[1].split(")", 1)[0].split(",")
            self.assertLessEqual(sum(int(v) for v in fade), (event.end - event.start) * 10)

    def test_no_particles_after_the_next_line_starts(self):
        _, ass, report = self.spans(line(1000, 2300, "particles"), line(2000, 3000, "particles"))
        first = [e for e, o in zip(ass.events, report.owners) if o["member"] == "m0"]
        self.assertTrue(any("\\p1" in e.text for e in first))
        self.assertTrue(all(e.start < 200 for e in first))

    def test_neighbour_mode_does_not_change_random_effects(self):
        alone = [self.export(line(1000, 2000, preset, neighbours=mode))[0].serialize()
                 for preset in ("shake", "particles") for mode in ("clip", "overlap")]
        self.assertEqual(alone[0], alone[1])
        self.assertEqual(alone[2], alone[3])
        params = get_effect("shake").resolve()
        self.assertEqual(FxContext.seeded("m", params).random(),
                         FxContext.seeded("m", {k: v for k, v in params.items() if k != "neighbours"}).random())


class Neighbours(unittest.TestCase):
    def test_pairs_need_one_place_and_order(self):
        doc, _ = song(line(1000, 2000), line(2000, 3000), line(2500, 3200), line(3300, 4000))
        events = {"m0": Event(start=100, end=200, style="Default", text="HH"),
                  "m1": Event(start=200, end=300, style="Default", text="HH"),
                  "m2": Event(start=250, end=320, style="Default", text="{\\pos(10,10)}HH"),
                  "m3": Event(start=330, end=400, style="Default", text="HH")}
        self.assertEqual(_song_neighbours(doc, events.get), [("m0", "m1", False)])
        doc.groups[2].flags.append("hidden")
        self.assertEqual(_song_neighbours(doc, events.get), [("m0", "m1", False), ("m1", "m3", False)])
        events["m3"] = Event(start=290, end=400, style="Default", text="HH")
        self.assertEqual(_song_neighbours(doc, events.get), [("m0", "m1", False), ("m1", "m3", True)])

    def test_choices_have_labels(self):
        spec = get_effect("glow").schema["neighbours"]
        self.assertEqual((spec.default, spec.label), ("clip", "同一位置的前后句"))
        self.assertEqual([CHOICE_LABELS[c] for c in spec.choices], ["不叠：前一句先消失", "允许叠（旧版效果）"])


if __name__ == "__main__":
    unittest.main()
