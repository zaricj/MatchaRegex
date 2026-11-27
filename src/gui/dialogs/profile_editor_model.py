"""
State of the profile editor (ported from Glint's ``PatternEditorViewModel``).

The editor never touches the file until :meth:`ProfileEditorModel.save`. It
edits a :class:`ProfileLibrary` working copy, re-validates after every change
(compiling a handful of regexes per keystroke is cheap) and compares against
the last saved snapshot to track unsaved changes. A file that changed on disk
since it was opened is never overwritten silently.
"""
from __future__ import annotations

import json
from enum import Enum, auto
from pathlib import Path
from typing import Any

from PySide6.QtCore import (
    QAbstractListModel,
    QAbstractTableModel,
    QModelIndex,
    QObject,
    QPersistentModelIndex,
    Qt,
    Signal,
)

from core.patterns.profiles import (
    DEFAULT_SEPARATOR,
    IssueField,
    PatternRule,
    Profile,
    ProfileLibrary,
    ValidationIssue,
    load_library,
    save_library,
)
from core.search.engine import ROW_MODE_MATCH

ModelIndex = QModelIndex | QPersistentModelIndex

# Custom role: the first validation message of an item (``str``) or ``None``.
IssueRole = Qt.ItemDataRole.UserRole + 1


class SaveOutcome(Enum):
    SAVED = auto()
    INVALID = auto()    # validation errors, nothing written
    CONFLICT = auto()   # file changed on disk since it was loaded, nothing written
    FAILED = auto()     # I/O error, see ``error_occurred``


# ======================================================== item models


class ProfileListModel(QAbstractListModel):
    """Editable list of profile names."""

    def __init__(self, editor: ProfileEditorModel) -> None:
        super().__init__(editor)
        self._editor = editor
        self._issues: dict[int, str] = {}

    def rowCount(self, parent: ModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._editor.library.profiles)

    def data(self, index: ModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid():
            return None
        profile = self._editor.library.profiles[index.row()]
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole):
            return profile.name
        if role in (Qt.ItemDataRole.ToolTipRole, IssueRole):
            return self._issues.get(index.row())
        return None

    def flags(self, index: ModelIndex) -> Qt.ItemFlag:
        base = super().flags(index)
        return base | Qt.ItemFlag.ItemIsEditable if index.isValid() else base

    def setData(self, index: ModelIndex, value: Any, role: int = Qt.ItemDataRole.EditRole) -> bool:  # noqa: N802
        if not index.isValid() or role != Qt.ItemDataRole.EditRole:
            return False
        return self._editor.rename_profile(index.row(), str(value))

    # -- mutation helpers (keep begin/end pairs in one place)

    def _reset(self) -> None:
        self.beginResetModel()
        self.endResetModel()

    def _insert(self, row: int, profile: Profile) -> None:
        self.beginInsertRows(QModelIndex(), row, row)
        self._editor.library.profiles.insert(row, profile)
        self.endInsertRows()

    def _remove(self, row: int) -> None:
        self.beginRemoveRows(QModelIndex(), row, row)
        del self._editor.library.profiles[row]
        self.endRemoveRows()

    def _row_changed(self, row: int) -> None:
        index = self.index(row)
        self.dataChanged.emit(index, index)

    def _set_issues(self, issues: dict[int, str]) -> None:
        if issues == self._issues:
            return
        self._issues = issues
        if self.rowCount():
            roles = [Qt.ItemDataRole.ToolTipRole, IssueRole]
            self.dataChanged.emit(self.index(0), self.index(self.rowCount() - 1), roles)


class PatternTableModel(QAbstractTableModel):
    """Editable ``Name | Header | Regex`` table of the current profile."""

    NAME_COLUMN, HEADER_COLUMN, REGEX_COLUMN = 0, 1, 2
    _HEADERS = ("Name", "Header", "Regex")
    _FIELDS = (IssueField.NAME, IssueField.HEADER, IssueField.REGEX)

    def __init__(self, editor: ProfileEditorModel) -> None:
        super().__init__(editor)
        self._editor = editor
        self._issues: dict[tuple[int, IssueField], str] = {}

    @property
    def _rules(self) -> list[PatternRule]:
        profile = self._editor.current_profile_data
        return profile.rules if profile is not None else []

    def rowCount(self, parent: ModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rules)

    def columnCount(self, parent: ModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._HEADERS)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole) -> Any:  # noqa: N802
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if orientation == Qt.Orientation.Horizontal:
            return self._HEADERS[section]
        return str(section + 1)

    def data(self, index: ModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid():
            return None
        rule = self._rules[index.row()]
        column = index.column()
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.EditRole):
            return (rule.name, rule.header, rule.regex)[column]
        if role in (Qt.ItemDataRole.ToolTipRole, IssueRole):
            issue = self._issues.get((index.row(), self._FIELDS[column]))
            if issue is None and role == Qt.ItemDataRole.ToolTipRole:
                if column == self.REGEX_COLUMN:
                    return rule.regex  # long regexes are elided in the grid
                if column == self.HEADER_COLUMN:
                    return ("Column for the whole match of a pattern without named groups.\n"
                            "Empty = 'Match'. Ignored when the regex has named groups.")
            return issue
        return None

    def flags(self, index: ModelIndex) -> Qt.ItemFlag:
        base = super().flags(index)
        return base | Qt.ItemFlag.ItemIsEditable if index.isValid() else base

    def setData(self, index: ModelIndex, value: Any, role: int = Qt.ItemDataRole.EditRole) -> bool:  # noqa: N802
        if not index.isValid() or role != Qt.ItemDataRole.EditRole:
            return False
        column = index.column()
        if column == self.NAME_COLUMN:
            return self._editor.rename_pattern(index.row(), str(value))
        if column == self.HEADER_COLUMN:
            return self._editor.set_pattern_header(index.row(), str(value))
        return self._editor.set_pattern_regex(index.row(), str(value))

    # -- mutation helpers

    def _reset(self) -> None:
        self.beginResetModel()
        self._issues = {}
        self.endResetModel()

    def _insert(self, row: int, rule: PatternRule) -> None:
        self.beginInsertRows(QModelIndex(), row, row)
        self._rules.insert(row, rule)
        self.endInsertRows()

    def _remove(self, row: int) -> None:
        self.beginRemoveRows(QModelIndex(), row, row)
        del self._rules[row]
        self.endRemoveRows()

    def _move(self, row: int, target: int) -> None:
        # Qt's destination is the row the item is inserted *before*.
        destination = target + 1 if target > row else target
        self.beginMoveRows(QModelIndex(), row, row, QModelIndex(), destination)
        rules = self._rules
        rules.insert(target, rules.pop(row))
        self.endMoveRows()

    def _cell_changed(self, row: int, column: int) -> None:
        index = self.index(row, column)
        self.dataChanged.emit(index, index)

    def _set_issues(self, issues: dict[tuple[int, IssueField], str]) -> None:
        if issues == self._issues:
            return
        self._issues = issues
        if self.rowCount():
            roles = [Qt.ItemDataRole.ToolTipRole, IssueRole]
            last = self.index(self.rowCount() - 1, self.columnCount() - 1)
            self.dataChanged.emit(self.index(0, 0), last, roles)


# ========================================================== editor model


class ProfileEditorModel(QObject):
    current_profile_changed = Signal(int)   # row, -1 when none
    profile_settings_changed = Signal()     # mode / segmentation / separator of the current profile
    columns_changed = Signal(list)
    issues_changed = Signal()               # re-query the *_issue() getters and summary()
    dirty_changed = Signal(bool)
    can_save_changed = Signal(bool)
    saved = Signal(str)                     # path of the written file
    error_occurred = Signal(str)

    def __init__(self, path: Path, initial_profile: str = "", parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._path = Path(path)
        self._library = ProfileLibrary()
        self._saved = ProfileLibrary()
        self._mtime_ns: int | None = None
        self._load_error = ""
        self._is_new_file = False

        self._current = -1
        self._issues: list[ValidationIssue] = []
        self._columns: list[str] = []
        self._dirty = False
        self._can_save = False

        self._profiles_model = ProfileListModel(self)
        self._patterns_model = PatternTableModel(self)

        self._load()
        names = self._library.names()
        self._select(names.index(initial_profile) if initial_profile in names else 0, force=True)
        self._revalidate()

    # ================================================================ getters

    @property
    def path(self) -> Path:
        return self._path

    @property
    def load_error(self) -> str:
        """Non-empty when the file exists but could not be parsed (saving is blocked)."""
        return self._load_error

    @property
    def library(self) -> ProfileLibrary:
        return self._library

    @property
    def profiles_model(self) -> ProfileListModel:
        return self._profiles_model

    @property
    def patterns_model(self) -> PatternTableModel:
        return self._patterns_model

    @property
    def current_profile(self) -> int:
        return self._current

    @property
    def current_profile_data(self) -> Profile | None:
        if 0 <= self._current < len(self._library.profiles):
            return self._library.profiles[self._current]
        return None

    @property
    def columns(self) -> list[str]:
        return list(self._columns)

    @property
    def is_dirty(self) -> bool:
        return self._dirty

    @property
    def can_save(self) -> bool:
        return self._can_save

    @property
    def issue_count(self) -> int:
        return len(self._issues)

    def separator_issue(self) -> str:
        return self._first_issue(self._current, None, IssueField.SEPARATOR)

    def profile_issue(self) -> str:
        """Profile-level problem of the current profile other than its name/separator."""
        return self._first_issue(self._current, None, IssueField.PROFILE)

    def pattern_issue(self, row: int) -> str:
        """All problems of one pattern of the current profile, one per line."""
        return "\n".join(i.message for i in self._issues if i.profile == self._current and i.rule == row)

    def pattern_regex(self, row: int) -> str:
        profile = self.current_profile_data
        if profile is None or not 0 <= row < len(profile.rules):
            return ""
        return profile.rules[row].regex

    def summary(self) -> str:
        """One line describing the editor state for the footer."""
        if self._load_error:
            return self._load_error.splitlines()[0]
        if self._issues:
            first = self._issues[0]
            more = f" (+{len(self._issues) - 1} more)" if len(self._issues) > 1 else ""
            return f"{self._issue_location(first)}: {first.message}{more}"
        count = len(self._library.profiles)
        rules = sum(len(p.rules) for p in self._library.profiles)
        state = "Unsaved changes" if self._dirty else ("New file" if self._is_new_file else "Saved")
        return f"{state} · {count} profile{'' if count == 1 else 's'}, {rules} pattern(s)"

    # =============================================================== commands

    def select_profile(self, row: int) -> None:
        self._select(row)

    def add_profile(self, duplicate: bool = False) -> int:
        """Insert a new (or a copy of the current) profile below the current one."""
        row = self._current + 1 if self._current >= 0 else len(self._library.profiles)
        source = self.current_profile_data
        if duplicate and source is not None:
            profile = Profile(
                name=self._library.unique_profile_name(f"{source.name}_copy"),
                mode=source.mode,
                segmentation=source.segmentation,
                separator=source.separator,
                rules=[PatternRule(r.name, r.regex, r.header) for r in source.rules],
                extra_base=dict(source.extra_base),
                extra=dict(source.extra),
            )
        else:
            profile = Profile(
                name=self._library.unique_profile_name(),
                mode=ROW_MODE_MATCH,
                segmentation="Auto",
                separator="",
                rules=[PatternRule("default", "")],
            )
        self._profiles_model._insert(row, profile)
        self._select(row, force=True)
        self._after_edit()
        return row

    def remove_profile(self, row: int) -> None:
        if not 0 <= row < len(self._library.profiles):
            return
        self._current = -1  # detach the table before its backing list disappears
        self._patterns_model._reset()
        self._profiles_model._remove(row)
        self._select(min(row, len(self._library.profiles) - 1), force=True)
        self._after_edit()

    def rename_profile(self, row: int, name: str) -> bool:
        profile = self._library.profiles[row]
        if name == profile.name:
            return False
        profile.name = name
        self._profiles_model._row_changed(row)
        self._after_edit()
        return True

    def set_mode(self, mode: str) -> None:
        self._set_profile_field("mode", mode)

    def set_segmentation(self, segmentation: str) -> None:
        profile = self.current_profile_data
        if profile is not None and segmentation == "Custom" and not profile.separator:
            profile.separator = DEFAULT_SEPARATOR   # a sensible start instead of an error
        self._set_profile_field("segmentation", segmentation)

    def set_separator(self, separator: str) -> None:
        self._set_profile_field("separator", separator)

    def add_pattern(self, after_row: int = -1) -> int:
        """Insert a new pattern below ``after_row`` (or at the end); return its row."""
        profile = self.current_profile_data
        if profile is None:
            return -1
        row = after_row + 1 if 0 <= after_row < len(profile.rules) else len(profile.rules)
        self._patterns_model._insert(row, PatternRule(profile.unique_rule_name(), ""))
        self._after_edit()
        return row

    def remove_pattern(self, row: int) -> None:
        profile = self.current_profile_data
        if profile is None or not 0 <= row < len(profile.rules):
            return
        self._patterns_model._remove(row)
        self._after_edit()

    def move_pattern(self, row: int, delta: int) -> int:
        """Move a pattern up (``-1``) or down (``+1``); return its new row.

        Order matters in block mode: for each column the first pattern with a
        non-empty match wins.
        """
        profile = self.current_profile_data
        if profile is None or not 0 <= row < len(profile.rules):
            return row
        target = row + delta
        if not 0 <= target < len(profile.rules) or target == row:
            return row
        self._patterns_model._move(row, target)
        self._after_edit()
        return target

    def rename_pattern(self, row: int, name: str) -> bool:
        return self._set_rule_field(row, "name", name, PatternTableModel.NAME_COLUMN)

    def set_pattern_header(self, row: int, header: str) -> bool:
        return self._set_rule_field(row, "header", header.strip(), PatternTableModel.HEADER_COLUMN)

    def set_pattern_regex(self, row: int, regex: str) -> bool:
        return self._set_rule_field(row, "regex", regex, PatternTableModel.REGEX_COLUMN)

    def revert(self) -> None:
        """Discard all unsaved changes."""
        name = self.current_profile_data.name if self.current_profile_data else ""
        self._library = self._saved.clone()
        self._reset_views(name)

    def reload(self) -> None:
        """Re-read the file from disk (discards unsaved changes)."""
        name = self.current_profile_data.name if self.current_profile_data else ""
        self._load_error = ""
        self._load()
        self._reset_views(name)

    def save(self, overwrite_external_changes: bool = False) -> SaveOutcome:
        if self._issues or self._load_error:
            return SaveOutcome.INVALID
        if not overwrite_external_changes and self._changed_on_disk():
            return SaveOutcome.CONFLICT
        try:
            save_library(self._path, self._library)
        except (OSError, TypeError, ValueError) as exc:
            self.error_occurred.emit(f"Could not save {self._path.name}:\n{exc}")
            return SaveOutcome.FAILED

        self._saved = self._library.clone()
        self._mtime_ns = self._stat_mtime()
        self._is_new_file = False
        self._after_edit()
        self.saved.emit(str(self._path))
        return SaveOutcome.SAVED

    # ================================================================ helpers

    def _select(self, row: int, force: bool = False) -> None:
        if not 0 <= row < len(self._library.profiles):
            row = -1
        if row == self._current and not force:
            return
        self._current = row
        self._patterns_model._reset()
        self._refresh_issue_views()
        self._update_columns()
        self.current_profile_changed.emit(row)
        self.profile_settings_changed.emit()

    def _set_profile_field(self, attr: str, value: str) -> None:
        profile = self.current_profile_data
        if profile is None or getattr(profile, attr) == value:
            return
        setattr(profile, attr, value)
        self.profile_settings_changed.emit()
        self._after_edit()

    def _set_rule_field(self, row: int, attr: str, value: str, column: int) -> bool:
        profile = self.current_profile_data
        if profile is None or not 0 <= row < len(profile.rules):
            return False
        rule = profile.rules[row]
        if getattr(rule, attr) == value:
            return False
        setattr(rule, attr, value)
        self._patterns_model._cell_changed(row, column)
        self._after_edit()
        return True

    def _load(self) -> None:
        if not self._path.exists():
            self._is_new_file = True
            self._library = ProfileLibrary()
        else:
            try:
                self._library = load_library(self._path)
            except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
                self._load_error = f"Could not open {self._path}: {exc}"
                self._library = ProfileLibrary()
        self._saved = self._library.clone()
        self._mtime_ns = self._stat_mtime()

    def _reset_views(self, select_name: str) -> None:
        self._current = -1
        self._patterns_model._reset()
        self._profiles_model._reset()
        names = self._library.names()
        self._select(names.index(select_name) if select_name in names else 0, force=True)
        self._after_edit()

    def _stat_mtime(self) -> int | None:
        try:
            return self._path.stat().st_mtime_ns
        except OSError:
            return None

    def _changed_on_disk(self) -> bool:
        return self._stat_mtime() != self._mtime_ns

    def _after_edit(self) -> None:
        self._revalidate()
        self._update_columns()

    def _revalidate(self) -> None:
        self._issues = self._library.validate()
        self._refresh_issue_views()

        dirty = self._library != self._saved or (self._is_new_file and bool(self._library.profiles))
        if dirty != self._dirty:
            self._dirty = dirty
            self.dirty_changed.emit(dirty)
        can_save = dirty and not self._issues and not self._load_error
        if can_save != self._can_save:
            self._can_save = can_save
            self.can_save_changed.emit(can_save)
        self.issues_changed.emit()

    def _refresh_issue_views(self) -> None:
        profiles: dict[int, str] = {}
        patterns: dict[tuple[int, IssueField], str] = {}
        for issue in self._issues:
            profiles.setdefault(issue.profile, issue.message)
            if issue.profile == self._current and issue.rule is not None:
                patterns.setdefault((issue.rule, issue.field), issue.message)
        self._profiles_model._set_issues(profiles)
        self._patterns_model._set_issues(patterns)

    def _update_columns(self) -> None:
        profile = self.current_profile_data
        columns = profile.preview_columns() if profile is not None else []
        if columns != self._columns:
            self._columns = columns
            self.columns_changed.emit(list(columns))

    def _first_issue(self, profile: int, rule: int | None, field: IssueField) -> str:
        for issue in self._issues:
            if issue.profile == profile and issue.rule == rule and issue.field is field:
                return issue.message
        return ""

    def _issue_location(self, issue: ValidationIssue) -> str:
        profile = self._library.profiles[issue.profile]
        name = profile.name or f"Profile #{issue.profile + 1}"
        if issue.rule is None:
            return name
        rule = profile.rules[issue.rule]
        return f"{name} › {rule.name or f'pattern #{issue.rule + 1}'}"
