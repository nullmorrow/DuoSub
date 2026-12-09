"""Per-project export options through the single-episode and season dialogs."""

from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from tests import test_help as fixtures
from PySide6.QtWidgets import QDialog, QMessageBox
from subkit.core import delivery, season_export
from subkit.core.readonly import ReadOnlyProject
from subkit.core.workspace import PROJECT_FILE, Project
from subkit.model.document import Document, Group, Member, Run
from subkit_app.session import EpisodeSession
from subkit_app.views.dialogs import ExportDialog
from subkit_app.views.season_export import SeasonExportDialog


class ExportPrefsTests(unittest.TestCase):
    setUpClass = classmethod(fixtures.HelpTests.setUpClass.__func__)
    dispose = fixtures.HelpTests.dispose

    def setUp(self):
        fixtures.HelpTests.setUp(self)
        self.enterContext(patch.object(EpisodeSession, "request_preview"))
        root = Path(self.tmp.name)
        self.a = self.make_project(root / "a", "甲")
        self.b = self.make_project(root / "b", "乙")
        self.output = root / "output"
        self.output.mkdir()

    @staticmethod
    def make_project(root, name):
        project = Project.create(root, name, translation="zh-Hant")
        episode = project.add_episode("E01")
        group = Group("g", "dialogue", ["m"])
        member = Member("m", "g", "zh-Hant", "translation", "dialogue", 0, 1000, runs=[Run("台詞")])
        episode.document = Document(episode=episode.id, groups=[group], members={"m": member})
        episode.save()
        return project

    def season_dialog(self, project):
        dialog = SeasonExportDialog(project, self.settings)
        self.addCleanup(dialog.deleteLater)
        return dialog

    def read_single(self, project):
        self.window.open_project(project.root)
        seen = []

        def reject(dialog):
            seen.append((dialog.name_format.currentData(), dialog.zh_both.isChecked()))
            return QDialog.DialogCode.Rejected

        with patch.object(ExportDialog, "exec", reject), patch.object(self.window, "_run_export_job") as job:
            self.window.export()
        job.assert_not_called()
        return seen[0]

    def stored(self, project):
        return Project.open(project.root).data.get("settings", {}).get("release", {})

    def test_single_uses_project_then_qsettings_then_defaults(self):
        self.assertEqual(self.read_single(self.a), ("short", False))
        self.settings.setValue("export/name_format", "family")
        self.settings.setValue("export/zh_both", "true")
        self.assertEqual(self.read_single(self.a), ("family", True))

        self.a.data["settings"]["release"] = {"name_format": "full", "zh_both": False, "blur": 1.0}
        self.a.save()
        self.assertEqual(self.read_single(self.a), ("full", False))
        self.assertEqual(self.read_single(self.b), ("family", True))
        self.assertNotIn("name_format", self.stored(self.b))

    def test_single_accept_copies_effective_values_once_without_changing_qsettings(self):
        self.settings.setValue("export/name_format", "family")
        self.settings.setValue("export/zh_both", True)
        self.window.open_project(self.a.root)
        project = self.window.project

        def accept(dialog):
            dialog.path.setText(str(self.output / "one.zh-Hant.ass"))
            return QDialog.DialogCode.Accepted

        with patch.object(ExportDialog, "exec", accept), \
                patch.object(self.window.session.episode, "validate", return_value=Mock(ok=True)), \
                patch.object(project, "save", wraps=project.save) as save, \
                patch.object(self.window, "_run_export_job", return_value=None) as job:
            self.window.export()
            self.window.export()
        save.assert_called_once_with()
        self.assertEqual(job.call_count, 2)
        self.assertEqual(job.call_args.kwargs["name_format"], "family")
        self.assertTrue(job.call_args.kwargs["zh_both"])
        self.assertEqual(self.stored(project)["name_format"], "family")
        self.assertTrue(self.stored(project)["zh_both"])
        self.assertEqual(self.settings.value("export/name_format"), "family")
        self.assertTrue(self.settings.value("export/zh_both", type=bool))

    def test_season_defaults_seeds_and_independent_project_values(self):
        default = self.season_dialog(self.a)
        self.assertEqual(default.suffix.currentText(), "zh-Hant")
        self.assertEqual(default.simplified_suffix.text(), "zh-Hans")
        self.assertEqual(default.traditional_suffix.text(), "zh-Hant")
        self.assertFalse(default.zh_both.isChecked())
        self.assertFalse(default.review_packet.isChecked())

        seeds = {"name_format": "family", "zh_both": True, "season_review": True,
                 "season_suffix": "global", "season_simplified_suffix": "global-hans",
                 "season_traditional_suffix": "global-hant"}
        for key, value in seeds.items():
            self.settings.setValue(f"export/{key}", value)
        project = self.a
        project.data["settings"]["release"] = {"season_review": False, "name_format": "given", "blur": 1.0}
        project.save()
        dialog = self.season_dialog(project)
        self.assertEqual(dialog.suffix.currentText(), "global")
        self.assertEqual(dialog.simplified_suffix.text(), "global-hans")
        self.assertEqual(dialog.traditional_suffix.text(), "global-hant")
        self.assertTrue(dialog.zh_both.isChecked())
        self.assertFalse(dialog.review_packet.isChecked())
        dialog.simplified_suffix.setText(" .project-hans. ")
        dialog.traditional_suffix.setText("project-hant")
        dialog.folder.setText(str(self.output))

        with patch.object(project, "save", wraps=project.save) as save:
            dialog.accept()
            self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
            reopened = self.season_dialog(project)
            self.assertEqual(reopened.folder.text(), str(self.output))
            reopened.accept()
            self.assertEqual(reopened.result(), QDialog.DialogCode.Accepted)
        save.assert_called_once_with()
        self.assertEqual(self.stored(project), {
            "name_format": "given", "zh_both": True, "season_review": False, "season_suffix": "global",
            "season_simplified_suffix": "project-hans", "season_traditional_suffix": "project-hant", "blur": 1.0,
        })
        for key, value in seeds.items():
            self.assertEqual(self.settings.value(f"export/{key}", type=type(value)), value)
        other = self.season_dialog(self.b)
        self.assertEqual(other.simplified_suffix.text(), "global-hans")
        self.assertEqual(other.traditional_suffix.text(), "global-hant")
        self.assertTrue(other.review_packet.isChecked())
        self.assertNotIn("season_simplified_suffix", self.stored(self.b))

        saved = ReadOnlyProject.open(project.root)
        delivery_items = delivery._season_plan(saved, season_export.season_entries(saved), self.output)
        self.assertEqual([(item.eid, item.target, item.direction) for item in delivery_items], dialog.chosen())

    def test_season_without_legacy_values_uses_defaults_and_keeps_qsettings_empty(self):
        dialog = self.season_dialog(self.a)
        dialog.folder.setText(str(self.output))
        dialog.accept()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
        self.assertEqual(self.stored(self.a), {
            "name_format": "short", "zh_both": False, "season_review": False, "season_suffix": "zh-Hant",
            "season_simplified_suffix": "zh-Hans", "season_traditional_suffix": "zh-Hant",
        })
        self.assertEqual([key for key in self.settings.allKeys() if key.startswith("export/")],
                         [f"export/season_folder/{self.a.data['id']}"])

    def test_season_cancel_and_failed_save_leave_project_and_settings_intact(self):
        project_file = self.a.root / PROJECT_FILE
        before = project_file.read_bytes()
        dialog = self.season_dialog(self.a)
        dialog.folder.setText(str(self.output))
        dialog.review_packet.setChecked(True)
        dialog.reject()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Rejected)
        self.assertEqual(project_file.read_bytes(), before)

        save = Mock(side_effect=OSError("只读工程"))
        with patch.object(self.a, "save", save), patch.object(QMessageBox, "warning") as warning:
            dialog.accept()
        save.assert_called_once_with()
        warning.assert_called_once()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Rejected)
        self.assertEqual(project_file.read_bytes(), before)
        self.assertEqual(self.a.data, Project.open(self.a.root).data)
        self.assertFalse(any(key.startswith("export/") for key in self.settings.allKeys()))
