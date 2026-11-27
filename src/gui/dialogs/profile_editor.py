"""
Profile editor dialog: edits the profile library JSON (layout + bindings only;
state and validation live in :class:`ProfileEditorModel`).

Ported from Glint's pattern editor and extended with the unified profile
fields (row mode, segmentation, per-pattern header). Replaces MatchaRegex's
old *Regex Expression Manager*.
"""
from __future__ import annotations

from PySide6.QtCore import QModelIndex, QSettings, QSignalBlocker, QSize, Qt, QUrl
from PySide6.QtGui import QCloseEvent, QColor, QDesktopServices, QKeySequence, QPalette, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListView,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSplitter,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableView,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from app_paths import APP_NAME
from core.search.segmenters import CUSTOM_MODE, SEGMENTATION_MODES
from gui.dialogs.profile_editor_model import IssueRole, PatternTableModel, ProfileEditorModel, SaveOutcome
from gui.main_window_ui import ROW_MODE_LABELS
from gui.widgets import ACCENT_TEXT, DANGER, MUTED, CodeEdit, FlowLayout, icon, mono_font, repolish, set_invalid

_GEOMETRY_KEY = "profile_editor/geometry"
_SPLITTER_KEY = "profile_editor/splitter"


def _label(text: str, name: str) -> QLabel:
    label = QLabel(text)
    label.setObjectName(name)
    return label


class IssueDelegate(QStyledItemDelegate):
    """Paints items that carry a validation issue in the danger colour with an alert icon."""

    def __init__(self, mono_columns: tuple[int, ...] = (), parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._mono_columns = mono_columns
        self._alert = icon("alert", DANGER, 14)

    def initStyleOption(self, option: QStyleOptionViewItem, index: QModelIndex) -> None:  # noqa: N802
        super().initStyleOption(option, index)
        if index.column() in self._mono_columns:
            option.font = mono_font()
        if index.data(IssueRole):
            danger = QColor(DANGER)
            for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive):
                option.palette.setColor(group, QPalette.ColorRole.Text, danger)
                option.palette.setColor(group, QPalette.ColorRole.HighlightedText, danger)
            option.icon = self._alert
            option.decorationSize = QSize(14, 14)
            option.features |= QStyleOptionViewItem.ViewItemFeature.HasDecoration

    def createEditor(self, parent: QWidget, option: QStyleOptionViewItem, index: QModelIndex) -> QWidget:  # noqa: N802
        editor = super().createEditor(parent, option, index)
        if index.column() in self._mono_columns:
            editor.setFont(mono_font())
        return editor


class ProfileEditorDialog(QDialog):
    """
    Edit profiles, their search settings and regexes, then save.
    After ``exec()``, :attr:`requested_profile` names a profile the user chose
    to load into the search (``""`` if none).
    """

    def __init__(self, model: ProfileEditorModel, settings: QSettings, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._vm = model
        self._settings = settings
        self._loading_regex = False
        self.requested_profile = ""

        self.setObjectName("ProfileEditor")
        self.setWindowTitle("Edit profiles")
        self.setMinimumSize(940, 600)
        self.resize(1220, 800)
        self.setSizeGripEnabled(True)

        self._build_ui()
        self._bind_model()
        self._apply_initial_state()
        self._restore_geometry()

    # ================================================================== layout

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        header = QHBoxLayout()
        header.setContentsMargins(24, 18, 24, 12)
        titles = QVBoxLayout()
        titles.setSpacing(2)
        titles.addWidget(_label("Pattern profiles", "DialogTitle"))
        self.path_label = _label(str(self._vm.path), "DialogPath")
        self.path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        titles.addWidget(self.path_label)
        header.addLayout(titles, 1)
        self.open_external_button = self._button(" Open JSON", "file", "Open the JSON file in your text editor")
        self.reload_button = self._button(" Reload", "undo", "Re-read the file from disk (discards unsaved changes)")
        header.addWidget(self.open_external_button)
        header.addWidget(self.reload_button)
        root.addLayout(header)

        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setHandleWidth(14)
        self.splitter.addWidget(self._build_profiles_pane())
        self.splitter.addWidget(self._build_profile_pane())
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setSizes([270, 950])
        body = QHBoxLayout()
        body.setContentsMargins(24, 0, 24, 18)
        body.addWidget(self.splitter)
        root.addLayout(body, 1)

        root.addWidget(self._build_footer())
        QShortcut(QKeySequence(QKeySequence.StandardKey.Save), self, activated=self._save)

    def _build_profiles_pane(self) -> QWidget:
        pane = QFrame()
        pane.setObjectName("EditorPane")
        layout = QVBoxLayout(pane)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        top = QHBoxLayout()
        top.addWidget(_label("PROFILES", "SectionTitle"), 1)
        self.add_profile_button = self._tool_button("plus", "Add profile")
        self.duplicate_profile_button = self._tool_button("copy", "Duplicate profile")
        self.remove_profile_button = self._tool_button("trash", "Remove profile")
        for button in (self.add_profile_button, self.duplicate_profile_button, self.remove_profile_button):
            top.addWidget(button)
        layout.addLayout(top)

        self.profile_list = QListView()
        self.profile_list.setObjectName("ProfileList")
        self.profile_list.setModel(self._vm.profiles_model)
        self.profile_list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.profile_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.profile_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.profile_list.setUniformItemSizes(True)
        self.profile_list.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked | QAbstractItemView.EditTrigger.EditKeyPressed)
        self.profile_delegate = IssueDelegate(parent=self.profile_list)
        self.profile_list.setItemDelegate(self.profile_delegate)
        layout.addWidget(self.profile_list, 1)
        layout.addWidget(_label("Double-click or F2 to rename.", "Hint"))
        return pane

    def _build_profile_pane(self) -> QWidget:
        self.profile_pane = QFrame()
        self.profile_pane.setObjectName("EditorPane")
        layout = QVBoxLayout(self.profile_pane)
        layout.setContentsMargins(18, 14, 18, 16)
        layout.setSpacing(8)

        # -- search settings
        form = QFormLayout()
        form.setHorizontalSpacing(12)
        form.setVerticalSpacing(8)
        settings_row = QHBoxLayout()
        self.mode_combo = QComboBox()
        for value, text in ROW_MODE_LABELS:
            self.mode_combo.addItem(text, value)
        self.segmentation_combo = QComboBox()
        self.segmentation_combo.addItems(SEGMENTATION_MODES)
        settings_row.addWidget(self.mode_combo, 1)
        settings_row.addWidget(_label("Segmentation", "FieldLabel"))
        settings_row.addWidget(self.segmentation_combo, 1)
        form.addRow(_label("Rows", "FieldLabel"), settings_row)

        self.separator_edit = QLineEdit()
        self.separator_edit.setFont(mono_font())
        self.separator_edit.setPlaceholderText(r"^(?P<time>\d{2}:\d{2}:\d{2})")
        form.addRow(_label("Separator", "FieldLabel"), self.separator_edit)
        layout.addLayout(form)
        self.separator_error = _label("", "FieldError")
        self.separator_error.setWordWrap(True)
        layout.addWidget(self.separator_error)
        self.separator_hint = _label(
            "Custom segmentation: every line the separator matches starts a new event block. "
            "Its named groups, e.g. (?P<time>…), become columns.", "Hint")
        self.separator_hint.setWordWrap(True)
        layout.addWidget(self.separator_hint)
        layout.addSpacing(6)

        # -- patterns table
        bar = QHBoxLayout()
        bar.setSpacing(6)
        bar.addWidget(_label("Patterns", "FieldLabel"), 1)
        self.add_pattern_button = self._tool_button("plus", "Add pattern below the selection")
        self.remove_pattern_button = self._tool_button("trash", "Remove pattern")
        self.move_up_button = self._tool_button("arrow-up", "Move up (in block mode earlier patterns win)")
        self.move_down_button = self._tool_button("arrow-down", "Move down")
        for button in (self.add_pattern_button, self.remove_pattern_button, self.move_up_button,
                       self.move_down_button):
            bar.addWidget(button)
        layout.addLayout(bar)

        self.pattern_table = QTableView()
        self.pattern_table.setObjectName("PatternTable")
        self.pattern_table.setModel(self._vm.patterns_model)
        self.pattern_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.pattern_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.pattern_table.setAlternatingRowColors(True)
        self.pattern_table.setShowGrid(False)
        self.pattern_table.setWordWrap(False)
        self.pattern_table.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.pattern_table.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked | QAbstractItemView.EditTrigger.EditKeyPressed)
        self.pattern_table.verticalHeader().setDefaultSectionSize(28)
        self.pattern_table.verticalHeader().setMinimumWidth(36)
        header = self.pattern_table.horizontalHeader()
        header.setHighlightSections(False)
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        header.setSectionResizeMode(PatternTableModel.NAME_COLUMN, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(PatternTableModel.HEADER_COLUMN, QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(PatternTableModel.REGEX_COLUMN, QHeaderView.ResizeMode.Stretch)
        header.resizeSection(PatternTableModel.NAME_COLUMN, 200)
        header.resizeSection(PatternTableModel.HEADER_COLUMN, 110)
        self.pattern_delegate = IssueDelegate(mono_columns=(PatternTableModel.REGEX_COLUMN,), parent=self.pattern_table)
        self.pattern_table.setItemDelegate(self.pattern_delegate)
        self.pattern_table.setMinimumHeight(160)
        layout.addWidget(self.pattern_table, 3)
        self.profile_error = _label("", "FieldError")
        layout.addWidget(self.profile_error)
        layout.addSpacing(6)

        # -- regex detail editor
        self.regex_title = _label("Regex", "FieldLabel")
        layout.addWidget(self.regex_title)
        self.regex_edit = CodeEdit()
        self.regex_edit.setObjectName("RegexEdit")
        self.regex_edit.setPlaceholderText("Select a pattern to edit its regex")
        self.regex_edit.setMinimumHeight(90)
        layout.addWidget(self.regex_edit, 2)
        self.regex_error = _label("", "FieldError")
        self.regex_error.setWordWrap(True)
        layout.addWidget(self.regex_error)
        layout.addWidget(_label(
            "Compiled with MULTILINE; use (?s) to let . match line breaks. "
            "Named groups (?P<name>…) become columns.", "Hint"))
        layout.addSpacing(6)

        # -- extracted columns
        layout.addWidget(_label("Extracted columns", "FieldLabel"))
        chips_host = QWidget()
        chips_host.setObjectName("ChipsHost")
        self.columns_flow = FlowLayout(chips_host)
        chips_scroll = QScrollArea()
        chips_scroll.setObjectName("ChipsScroll")
        chips_scroll.setWidget(chips_host)
        chips_scroll.setWidgetResizable(True)
        chips_scroll.setFrameShape(QFrame.Shape.NoFrame)
        chips_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        chips_scroll.setMaximumHeight(76)
        layout.addWidget(chips_scroll)
        return self.profile_pane

    def _build_footer(self) -> QWidget:
        footer = QFrame()
        footer.setObjectName("DialogFooter")
        layout = QHBoxLayout(footer)
        layout.setContentsMargins(24, 14, 24, 14)
        layout.setSpacing(8)
        self.summary_label = _label("", "Summary")
        self.summary_label.setWordWrap(True)
        layout.addWidget(self.summary_label, 1)

        self.revert_button = self._button(" Revert", "undo", "Discard all unsaved changes")
        self.revert_button.setProperty("variant", "ghost")
        self.use_button = QPushButton("Load into Search")
        self.use_button.setProperty("variant", "accent")
        self.use_button.setToolTip("Close the editor and load the selected profile into the search")
        self.close_button = QPushButton("Close")
        self.save_button = QPushButton("  Save")
        self.save_button.setProperty("variant", "primary")
        self.save_button.setIcon(icon("save", ACCENT_TEXT))
        self.save_button.setMinimumWidth(110)
        self.save_button.setToolTip("Save to disk (Ctrl+S)")
        for button in (self.revert_button, self.use_button, self.close_button, self.save_button):
            # Enter inside an editor must never trigger Save/Revert by accident.
            button.setAutoDefault(False)
            button.setDefault(False)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            layout.addWidget(button)
        return footer

    @staticmethod
    def _tool_button(icon_name: str, tooltip: str) -> QToolButton:
        button = QToolButton()
        button.setIcon(icon(icon_name, MUTED))
        button.setToolTip(tooltip)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        return button

    @staticmethod
    def _button(text: str, icon_name: str, tooltip: str) -> QPushButton:
        button = QPushButton(text)
        button.setIcon(icon(icon_name, MUTED))
        button.setToolTip(tooltip)
        button.setAutoDefault(False)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        return button

    # ================================================================ binding

    def _bind_model(self) -> None:
        vm = self._vm

        # View -> model
        self.profile_list.selectionModel().currentRowChanged.connect(
            lambda current, _prev: vm.select_profile(current.row()))
        self.add_profile_button.clicked.connect(lambda: self._add_profile(duplicate=False))
        self.duplicate_profile_button.clicked.connect(lambda: self._add_profile(duplicate=True))
        self.remove_profile_button.clicked.connect(self._remove_profile)
        self.mode_combo.currentIndexChanged.connect(lambda _i: vm.set_mode(self.mode_combo.currentData()))
        self.segmentation_combo.currentTextChanged.connect(vm.set_segmentation)
        self.separator_edit.textEdited.connect(vm.set_separator)
        self.pattern_table.selectionModel().currentRowChanged.connect(
            lambda current, _prev: self._load_regex_editor(current.row()))
        self.add_pattern_button.clicked.connect(self._add_pattern)
        self.remove_pattern_button.clicked.connect(self._remove_pattern)
        self.move_up_button.clicked.connect(lambda: self._move_pattern(-1))
        self.move_down_button.clicked.connect(lambda: self._move_pattern(+1))
        self.regex_edit.textChanged.connect(self._on_regex_edited)
        self.save_button.clicked.connect(self._save)
        self.revert_button.clicked.connect(self._revert)
        self.reload_button.clicked.connect(self._reload)
        self.open_external_button.clicked.connect(self._open_external)
        self.use_button.clicked.connect(self._use_profile)
        self.close_button.clicked.connect(self.reject)

        # Model -> view
        vm.current_profile_changed.connect(self._on_profile_changed)
        vm.profile_settings_changed.connect(self._show_profile_settings)
        vm.columns_changed.connect(self._set_columns)
        vm.issues_changed.connect(self._update_issues)
        vm.dirty_changed.connect(self._on_dirty_changed)
        vm.can_save_changed.connect(self.save_button.setEnabled)
        vm.error_occurred.connect(lambda message: QMessageBox.critical(self, "Save failed", message))

        patterns = vm.patterns_model
        patterns.dataChanged.connect(self._on_patterns_data_changed)
        for signal in (patterns.rowsInserted, patterns.rowsRemoved, patterns.rowsMoved, patterns.modelReset):
            signal.connect(self._update_pattern_buttons)

    def _apply_initial_state(self) -> None:
        self._on_profile_changed(self._vm.current_profile)
        self._set_columns(self._vm.columns)
        self._on_dirty_changed(self._vm.is_dirty)
        self.save_button.setEnabled(self._vm.can_save)
        self._update_issues()
        if self._vm.load_error:
            QMessageBox.warning(self, "Could not open profiles",
                                f"{self._vm.load_error}\n\nFix the file (Open JSON), then press Reload.")

    # ============================================================ model -> view

    def _on_profile_changed(self, row: int) -> None:
        index = self._vm.profiles_model.index(row) if row >= 0 else QModelIndex()
        if self.profile_list.currentIndex() != index:
            with QSignalBlocker(self.profile_list.selectionModel()):
                self.profile_list.setCurrentIndex(index)
        has_profile = row >= 0
        self.profile_pane.setEnabled(has_profile)
        self.remove_profile_button.setEnabled(has_profile)
        self.duplicate_profile_button.setEnabled(has_profile)
        self._show_profile_settings()
        first = self._vm.patterns_model.index(0, 0)
        self.pattern_table.setCurrentIndex(first)  # invalid index if the table is empty
        self._load_regex_editor(first.row())

    def _show_profile_settings(self) -> None:
        profile = self._vm.current_profile_data
        mode = profile.mode if profile else ""
        segmentation = profile.segmentation if profile else "Auto"
        separator = profile.separator if profile else ""
        with QSignalBlocker(self.mode_combo):
            self.mode_combo.setCurrentIndex(max(0, self.mode_combo.findData(mode)))
        with QSignalBlocker(self.segmentation_combo):
            self.segmentation_combo.setCurrentText(segmentation)
        if self.separator_edit.text() != separator:
            with QSignalBlocker(self.separator_edit):
                self.separator_edit.setText(separator)
                self.separator_edit.setCursorPosition(0)
        custom = segmentation == CUSTOM_MODE
        self.separator_edit.setEnabled(custom)
        self.separator_hint.setVisible(custom)

    def _set_columns(self, columns: list[str]) -> None:
        self.columns_flow.clear()
        if not columns:
            self.columns_flow.addWidget(_label("No columns yet", "ChipEmpty"))
        for column in columns:
            self.columns_flow.addWidget(_label(column, "Chip"))
        self.columns_flow.parentWidget().updateGeometry()

    def _update_issues(self) -> None:
        vm = self._vm
        separator_issue = vm.separator_issue()
        self.separator_error.setText(separator_issue)
        self.separator_error.setVisible(bool(separator_issue))
        set_invalid(self.separator_edit, bool(separator_issue))

        profile_issue = vm.profile_issue()
        self.profile_error.setText(profile_issue)
        self.profile_error.setVisible(bool(profile_issue))

        row = self._current_pattern_row()
        pattern_issue = vm.pattern_issue(row) if row >= 0 else ""
        self.regex_error.setText(pattern_issue)
        self.regex_error.setVisible(bool(pattern_issue))
        set_invalid(self.regex_edit, bool(pattern_issue))

        self.summary_label.setText(vm.summary())
        tone = "danger" if vm.issue_count or vm.load_error else ("warning" if vm.is_dirty else "")
        if self.summary_label.property("tone") != tone:
            self.summary_label.setProperty("tone", tone)
            repolish(self.summary_label)
        self._update_use_button()

    def _on_dirty_changed(self, dirty: bool) -> None:
        self.revert_button.setEnabled(dirty)
        self.setWindowTitle(f"Edit profiles{' •' if dirty else ''} — {self._vm.path.name} — {APP_NAME}")
        self._update_use_button()

    def _update_use_button(self) -> None:
        # Only saved profiles can be loaded: the search reads them from disk.
        self.use_button.setEnabled(self._vm.current_profile_data is not None and not self._vm.is_dirty)

    def _on_patterns_data_changed(self, top_left: QModelIndex, bottom_right: QModelIndex, roles: list[int]) -> None:
        if roles and Qt.ItemDataRole.EditRole not in roles and Qt.ItemDataRole.DisplayRole not in roles:
            return  # issue-only refresh
        row = self._current_pattern_row()
        if top_left.row() <= row <= bottom_right.row():
            if self.regex_edit.toPlainText() != self._vm.pattern_regex(row):
                self._load_regex_editor(row)
            self.regex_title.setText(self._regex_title(row))

    def _update_pattern_buttons(self, *_: object) -> None:
        row = self._current_pattern_row()
        count = self._vm.patterns_model.rowCount()
        self.remove_pattern_button.setEnabled(row >= 0)
        self.move_up_button.setEnabled(row > 0)
        self.move_down_button.setEnabled(0 <= row < count - 1)

    # ============================================================ view -> model

    def _current_pattern_row(self) -> int:
        index = self.pattern_table.currentIndex()
        return index.row() if index.isValid() else -1

    def _regex_title(self, row: int) -> str:
        if row < 0:
            return "Regex"
        name = self._vm.patterns_model.index(row, PatternTableModel.NAME_COLUMN).data()
        return f"Regex — {name}" if name else "Regex"

    def _load_regex_editor(self, row: int) -> None:
        self._loading_regex = True
        try:
            self.regex_edit.setPlainText(self._vm.pattern_regex(row) if row >= 0 else "")
        finally:
            self._loading_regex = False
        self.regex_edit.setEnabled(row >= 0)
        self.regex_title.setText(self._regex_title(row))
        self._update_pattern_buttons()
        self._update_issues()

    def _on_regex_edited(self) -> None:
        row = self._current_pattern_row()
        if self._loading_regex or row < 0:
            return
        self._vm.set_pattern_regex(row, self.regex_edit.toPlainText())

    def _add_profile(self, duplicate: bool) -> None:
        row = self._vm.add_profile(duplicate=duplicate)
        index = self._vm.profiles_model.index(row)
        self.profile_list.scrollTo(index)
        self.profile_list.edit(index)

    def _remove_profile(self) -> None:
        profile = self._vm.current_profile_data
        if profile is None:
            return
        if profile.rules:
            answer = QMessageBox.question(
                self, "Remove profile",
                f"Remove profile '{profile.name}' and its {len(profile.rules)} pattern(s)?\n\n"
                "Nothing is written to disk until you save.")
            if answer != QMessageBox.StandardButton.Yes:
                return
        self._vm.remove_profile(self._vm.current_profile)

    def _add_pattern(self) -> None:
        row = self._vm.add_pattern(self._current_pattern_row())
        if row < 0:
            return
        index = self._vm.patterns_model.index(row, PatternTableModel.NAME_COLUMN)
        self.pattern_table.setCurrentIndex(index)
        self.pattern_table.scrollTo(index)
        self.pattern_table.edit(index)

    def _remove_pattern(self) -> None:
        row = self._current_pattern_row()
        if row < 0:
            return
        self._vm.remove_pattern(row)
        count = self._vm.patterns_model.rowCount()
        next_index = self._vm.patterns_model.index(min(row, count - 1), 0)
        self.pattern_table.setCurrentIndex(next_index)
        self._load_regex_editor(next_index.row())

    def _move_pattern(self, delta: int) -> None:
        row = self._current_pattern_row()
        if row < 0:
            return
        new_row = self._vm.move_pattern(row, delta)
        self.pattern_table.setCurrentIndex(self._vm.patterns_model.index(new_row, 0))
        self._update_pattern_buttons()

    def _save(self) -> bool:
        self._commit_open_editors()
        outcome = self._vm.save()
        if outcome is SaveOutcome.CONFLICT:
            answer = QMessageBox.warning(
                self, "File changed on disk",
                f"{self._vm.path.name} was modified outside the editor since it was opened.\n\n"
                "Overwrite it with your version? (Choose No and press Reload to see the other version.)",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if answer == QMessageBox.StandardButton.Yes:
                outcome = self._vm.save(overwrite_external_changes=True)
        elif outcome is SaveOutcome.INVALID:
            QMessageBox.warning(self, "Cannot save",
                                f"Fix the {max(1, self._vm.issue_count)} problem(s) first:\n\n{self._vm.summary()}")
        return outcome is SaveOutcome.SAVED

    def _revert(self) -> None:
        if QMessageBox.question(self, "Revert changes", "Discard all unsaved changes?") == QMessageBox.StandardButton.Yes:
            self._vm.revert()

    def _reload(self) -> None:
        if self._vm.is_dirty and QMessageBox.question(
                self, "Reload", "Discard unsaved changes and re-read the file from disk?"
        ) != QMessageBox.StandardButton.Yes:
            return
        self._vm.reload()
        if self._vm.load_error:
            QMessageBox.warning(self, "Could not open profiles", self._vm.load_error)

    def _open_external(self) -> None:
        if not self._vm.path.exists():
            QMessageBox.information(self, "Open JSON", "The file does not exist yet. Save first.")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._vm.path)))

    def _use_profile(self) -> None:
        profile = self._vm.current_profile_data
        if profile is None or self._vm.is_dirty:
            return
        self.requested_profile = profile.name
        self._store_geometry()
        self.accept()

    def _commit_open_editors(self) -> None:
        """Finish an in-progress inline edit so Save sees the latest text."""
        for view in (self.profile_list, self.pattern_table):
            if view.state() == QAbstractItemView.State.EditingState:
                view.setFocus()  # focus change commits the delegate's editor

    # ============================================================== closing

    def reject(self) -> None:
        """Close (Esc / Close / window ✕): ask before dropping unsaved changes."""
        self._commit_open_editors()
        if self._vm.is_dirty:
            answer = QMessageBox.question(
                self, "Unsaved changes", "Save your changes to the profiles before closing?",
                QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Save)
            if answer == QMessageBox.StandardButton.Cancel:
                return
            if answer == QMessageBox.StandardButton.Save and not self._save():
                return
        self._store_geometry()
        super().reject()

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        # Route the window ✕ through reject() so a cancelled prompt keeps the dialog open.
        event.ignore()
        self.reject()

    def _restore_geometry(self) -> None:
        if geometry := self._settings.value(_GEOMETRY_KEY):
            self.restoreGeometry(geometry)
        if state := self._settings.value(_SPLITTER_KEY):
            self.splitter.restoreState(state)

    def _store_geometry(self) -> None:
        self._settings.setValue(_GEOMETRY_KEY, self.saveGeometry())
        self._settings.setValue(_SPLITTER_KEY, self.splitter.saveState())
