"""Headless smoke tests of the main window and the profile editor dialog."""
from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QMessageBox

import gui.main_window as main_window_module
from app_paths import DEFAULT_PROFILES_FILE
from gui.dialogs.profile_editor import ProfileEditorDialog
from gui.dialogs.profile_editor_model import ProfileEditorModel


@pytest.fixture
def window(qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Never touch the user's real settings or profile library.
    ini = str(tmp_path / "settings.ini")
    monkeypatch.setattr(main_window_module, "QSettings", lambda *_: QSettings(ini, QSettings.Format.IniFormat))
    monkeypatch.setattr(main_window_module, "PROFILES_FILE", tmp_path / "config" / "profiles.json")
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: QMessageBox.StandardButton.Ok)
    win = main_window_module.MainWindow()
    yield win
    win.deleteLater()


def test_library_is_seeded_and_menu_lists_profiles(window) -> None:
    assert window.profiles_path.read_bytes() == DEFAULT_PROFILES_FILE.read_bytes()
    titles = [a.text() for a in window.ui.menuProfiles.actions()]
    assert "lobster_log" in titles and "https_request_logs" in titles


def test_loading_a_profile_applies_patterns_and_options(window) -> None:
    window.load_profile("sql_exceptions")
    ui = window.ui
    assert ui.combobox_segmentation_mode.currentText() == "Custom"
    assert ui.line_edit_separator.isEnabled() and ui.line_edit_separator.text()
    assert ui.combobox_row_mode.currentData() == "block"
    assert [p.name for p in window.patterns] == ["sql_exception", "check_failed_for_db"]
    assert ui.list_widget_regex.count() == 2
    assert ui.label_active_patterns.text() == "Active · sql_exceptions"


def test_search_options_from_window(window, tmp_path: Path) -> None:
    window.load_profile("sql_exceptions")
    window.ui.line_edit_files_folder.setText(str(tmp_path))
    window.ui.line_edit_keyword.setText("sql")
    window.ui.checkbox_normalize_timestamps.setChecked(True)
    options = window._search_options()
    assert options is not None
    assert (options.segmentation_mode, options.row_mode, options.keyword) == ("Custom", "block", "sql")
    assert options.normalize_timestamps and len(options.patterns) == 2


def test_profile_editor_dialog_opens(window) -> None:
    model = ProfileEditorModel(window.profiles_path, initial_profile="lobster_log")
    dialog = ProfileEditorDialog(model, window.settings, parent=window)
    assert dialog.profile_list.currentIndex().data() == "lobster_log"
    assert dialog.separator_edit.isEnabled()
    assert dialog.pattern_table.model().rowCount() == 19
    assert dialog.use_button.isEnabled() and not dialog.save_button.isEnabled()
    dialog.segmentation_combo.setCurrentText("Line")
    assert model.is_dirty and not dialog.separator_edit.isEnabled() and not dialog.use_button.isEnabled()
    model.revert()
    dialog.deleteLater()
