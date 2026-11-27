"""Profile editor model (headless, no dialog)."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from gui.dialogs.profile_editor_model import IssueRole, PatternTableModel, ProfileEditorModel, SaveOutcome

SAMPLE = {
    "alpha": {
        "mode": "block",
        "base": {"segmentation": "Custom", "separator": r"^(?P<time>\d{2}:\d{2}:\d{2})"},
        "patterns": {"first": r"user=(?P<user>\w+)", "second": r"id=(?P<id>\d+)"},
    },
    "beta": {
        "mode": "match",
        "base": {"segmentation": "Line", "separator": ""},
        "patterns": {"default": r"(?P<msg>.+)"},
    },
}


@pytest.fixture
def config_file(tmp_path: Path) -> Path:
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps(SAMPLE), encoding="utf-8")
    return path


@pytest.fixture
def editor(qapp: QApplication, config_file: Path) -> ProfileEditorModel:
    return ProfileEditorModel(config_file, initial_profile="alpha")


def _saved(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_opens_on_initial_profile(editor: ProfileEditorModel) -> None:
    assert editor.current_profile == 0
    assert editor.columns == ["time", "user", "id"]
    assert not editor.is_dirty and not editor.can_save


def test_edit_marks_dirty_and_editing_back_clears_it(editor: ProfileEditorModel) -> None:
    editor.set_separator("^X")
    assert editor.is_dirty and editor.can_save
    editor.set_separator(r"^(?P<time>\d{2}:\d{2}:\d{2})")
    assert not editor.is_dirty


def test_invalid_regex_blocks_save_and_is_shown_in_table(editor: ProfileEditorModel, config_file: Path) -> None:
    editor.set_pattern_regex(0, "(")
    assert not editor.can_save
    assert editor.save() is SaveOutcome.INVALID
    index = editor.patterns_model.index(0, PatternTableModel.REGEX_COLUMN)
    assert index.data(IssueRole).startswith("Invalid regex")
    assert _saved(config_file) == SAMPLE


def test_custom_segmentation_requires_separator(editor: ProfileEditorModel) -> None:
    editor.set_separator("")
    assert editor.separator_issue() == "Custom segmentation needs an event separator."
    editor.set_segmentation("Auto")
    assert editor.separator_issue() == ""


def test_switching_to_custom_prefills_separator(editor: ProfileEditorModel) -> None:
    editor.select_profile(1)
    editor.set_segmentation("Custom")
    assert editor.current_profile_data.separator
    assert editor.separator_issue() == ""


def test_save_writes_unified_format(editor: ProfileEditorModel, config_file: Path) -> None:
    editor.set_mode("match")
    editor.set_pattern_header(1, "Ignored because of groups")
    editor.move_pattern(1, -1)
    assert editor.save() is SaveOutcome.SAVED
    data = _saved(config_file)["alpha"]
    assert data["mode"] == "match"
    assert list(data["patterns"]) == ["second", "first"]
    assert data["patterns"]["second"] == {"regex": r"id=(?P<id>\d+)", "header": "Ignored because of groups"}
    assert not editor.is_dirty


def test_add_duplicate_and_remove_profiles(editor: ProfileEditorModel) -> None:
    row = editor.add_profile(duplicate=True)
    assert editor.library.profiles[row].name == "alpha_copy"
    assert len(editor.library.profiles[row].rules) == 2
    editor.remove_profile(row)
    assert editor.library.names() == ["alpha", "beta"]
    assert not editor.is_dirty


def test_conflict_when_file_changed_on_disk(editor: ProfileEditorModel, config_file: Path) -> None:
    editor.set_mode("match")
    config_file.write_text(json.dumps({"other": SAMPLE["beta"]}), encoding="utf-8")
    os.utime(config_file, ns=(1, 1))  # make sure the mtime differs on coarse file systems
    assert editor.save() is SaveOutcome.CONFLICT
    assert editor.save(overwrite_external_changes=True) is SaveOutcome.SAVED


def test_reload_reads_disk(editor: ProfileEditorModel, config_file: Path) -> None:
    config_file.write_text(json.dumps({"other": SAMPLE["beta"]}), encoding="utf-8")
    editor.reload()
    assert editor.library.names() == ["other"]
    assert editor.patterns_model.index(0, 0).data(Qt.ItemDataRole.DisplayRole) == "default"


def test_broken_file_blocks_saving(qapp: QApplication, tmp_path: Path) -> None:
    path = tmp_path / "profiles.json"
    path.write_text("{ not json", encoding="utf-8")
    editor = ProfileEditorModel(path)
    assert editor.load_error
    editor.add_profile()
    assert editor.save() is SaveOutcome.INVALID
    assert path.read_text(encoding="utf-8") == "{ not json"
