"""Offscreen direction font controls and persistence through template versions."""

from dataclasses import replace
import unittest
from unittest.mock import patch

from PySide6.QtCore import QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QDialog, QPushButton

from subkit.core.workspace import PROJECT_FILE, Project
from subkit_app import help as help_ui
from subkit_app.views.template_editor import DirectionFontsDialog, TemplateDialog, TemplateEditor, _font_box
from tests.test_render_check_ui import ToolchainUI


class DirectionFontsUI(ToolchainUI, unittest.TestCase):
    def edit_template(self, operation, *, save):
        errors = []

        def edit():
            dialog = self.window.findChild(TemplateDialog)
            try:
                operation(dialog.editor)
                dialog.done(QDialog.DialogCode.Accepted if save else QDialog.DialogCode.Rejected)
            except BaseException as exc:
                errors.append(exc)
                dialog.reject()

        self.app.sendPostedEvents()
        QTimer.singleShot(0, edit)
        with patch.object(TemplateEditor, "_background"):
            self.window.action_hub.action("project.template").trigger()
        if errors:
            raise errors[0]

    def edit_fonts(self, editor, operation):
        errors = []

        def edit():
            dialog = editor.findChild(DirectionFontsDialog)
            try:
                operation(dialog)
            except BaseException as exc:
                errors.append(exc)
            finally:
                if dialog.isVisible():
                    dialog.reject()

        QTimer.singleShot(0, edit)
        editor.btn_direction_fonts.click()
        if errors:
            raise errors[0]

    def test_scheme_order_and_template_versions(self):
        template = self.project.data["template"]
        original = (self.project.root / PROJECT_FILE).read_bytes()
        initial_version = template["version"]
        initial_template = self.project.template_path()
        self.assertTrue(initial_template.is_file())

        def customize(editor):
            # Keep the current scheme's other properties, while providing distinct font names.
            editor.fonts = replace(editor.fonts, cn_hans="简体字体", cn_hant="繁體字體")

            def edit(dialog):
                dialog.mappings.append(("繁體字體", "用户自选", ""))
                fill = next(b for b in dialog.findChildren(QPushButton) if b.text() == "按字体方案填入")
                fill.click()
                fill.click()
                self.assertEqual(list(dialog.mappings.values()),
                                 [("繁體字體", "用户自选", ""), ("简体字体", "", "繁體字體")])
                candidates = dialog.fallbacks["simplified"]
                candidates.append(("补字二",))
                candidates.append(("补字一",))
                box = candidates.table.cellWidget(1, 0)
                self.app.processEvents()
                QTest.mouseClick(box.lineEdit(), Qt.MouseButton.LeftButton)
                self.assertEqual(candidates.table.currentRow(), 1)
                reference = _font_box()
                self.assertEqual(box.insertPolicy(), reference.insertPolicy())
                self.assertEqual(box.completer().model().rowCount(), reference.completer().model().rowCount())
                next(b for b in candidates.findChildren(QPushButton) if b.text() == "上移").click()
                dialog.fallbacks["traditional"].append(("繁体候选",))
                with patch.object(help_ui, "open_manual") as manual:
                    QTest.keyClick(dialog, Qt.Key.Key_F1)
                    manual.assert_called_once_with("template")
                dialog.accept()
                self.assertFalse(dialog.isVisible())
            self.edit_fonts(editor, edit)

        self.edit_template(customize, save=True)
        expected = {"simplified": {"map": {"繁體字體": "用户自选"}, "fallback": ["补字一", "补字二"]},
                    "traditional": {"map": {"简体字体": "繁體字體"}, "fallback": ["繁体候选"]}}
        persisted = Project.open(self.project.root).data["template"]
        self.assertEqual(persisted["direction_fonts"], expected)
        self.assertEqual(persisted["version"], initial_version + 1)
        backup, = (self.project.root / "journal" / "backups").glob("*换字体前.json")
        self.assertEqual(backup.read_bytes(), original)
        self.assertTrue(initial_template.is_file())

        self.edit_template(lambda editor: self.assertEqual(editor.direction_fonts, expected), save=True)
        self.assertEqual(Project.open(self.project.root).data["template"]["direction_fonts"], expected)
        self.assertEqual(self.project.data["template"]["version"], initial_version + 2)

    def test_validation_cancel_and_clear(self):
        original = (self.project.root / PROJECT_FILE).read_bytes()
        def check(editor):
            def edit(dialog):
                dialog.mappings.append(("有,逗号", "目标", ""))
                dialog.accept()
                self.assertTrue(dialog.isVisible())
                self.assertIn("逗号", dialog.error.text())
                dialog.mappings.table.cellWidget(0, 0).setEditText(" Origin ")
                dialog.mappings.append(("origin", "另一目标", ""))
                dialog.accept()
                self.assertIn("重复登记字体", dialog.error.text())
                dialog.mappings.table.selectRow(1)
                next(b for b in dialog.mappings.findChildren(QPushButton) if b.text() == "删除").click()
                dialog.accept()
                self.assertFalse(dialog.isVisible())
            self.edit_fonts(editor, edit)

        self.edit_template(check, save=False)
        self.assertEqual((self.project.root / PROJECT_FILE).read_bytes(), original)
        self.edit_template(check, save=True)
        self.assertEqual(self.project.data["template"]["direction_fonts"],
                         {"simplified": {"map": {"Origin": "目标"}, "fallback": []}})

        def clear(editor):
            def edit(dialog):
                dialog.mappings.table.selectRow(0)
                next(b for b in dialog.mappings.findChildren(QPushButton) if b.text() == "删除").click()
                dialog.accept()
            self.edit_fonts(editor, edit)

        self.edit_template(clear, save=True)
        self.assertNotIn("direction_fonts", Project.open(self.project.root).data["template"])
