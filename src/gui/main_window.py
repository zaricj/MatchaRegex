"""Main window: wires the layout (:mod:`gui.main_window_ui`) to the search engine and profiles."""
from __future__ import annotations

import itertools
import os
import re
import subprocess
import sys
import webbrowser
from pathlib import Path

from PySide6.QtCore import QSettings, QSortFilterProxyModel, Qt, QThreadPool, QTimer, QUrl, Slot
from PySide6.QtGui import QAction, QCloseEvent, QDesktopServices, QGuiApplication, QPixmap
from PySide6.QtWidgets import QFileDialog, QInputDialog, QMainWindow, QMessageBox, QSplitter

from app_paths import APP_ICON_FILE, APP_NAME, DEFAULT_PROFILES_FILE, IMAGES_DIR, PROFILES_FILE, STYLE_FILE
from core.analysis.count_occurrences import count_occurrences_by_key
from core.patterns.profiles import (
    PatternRule,
    Profile,
    ProfileLibrary,
    ensure_library,
    load_library,
    regex_error,
    save_library,
    unique_name,
)
from core.patterns.regex_builder import RegexBuilder
from core.search.engine import ROW_MODE_BLOCK, PatternDef, PatternError, SearchOptions, prepare_search
from core.search.segmenters import CUSTOM_MODE
from gui.main_window_ui import SEPARATOR_TOOLTIP, Ui_MainWindow
from gui.results_model import ResultsTableModel
from gui.widgets import set_invalid
from gui.workers import ExportTask, SearchWorker

EXPORT_FILTER_XLSX = "Excel Workbook (*.xlsx)"
EXPORT_FILTER_CSV = "CSV, comma separated (*.csv)"
EXPORT_FILTER_CSV_SEMI = "CSV, semicolon separated - Excel in EU locales (*.csv)"

# Counting files is done on the GUI thread, so stop early on huge trees.
_FILE_COUNT_CAP = 10_000

# Inputs remembered between sessions (QSettings key → widget attribute).
_REMEMBERED_TEXT = {
    "search/folder": "line_edit_files_folder",
    "search/file_patterns": "line_edit_file_pattern",
    "search/separator": "line_edit_separator",
    "search/keyword": "line_edit_keyword",
}
_REMEMBERED_CHECKS = {
    "search/whole_file": "checkbox_multiline_search",
    "search/parallel": "checkbox_enable_parallel_processing",
    "search/normalize_timestamps": "checkbox_normalize_timestamps",
}


def _restore_window_state(window: QMainWindow, settings: QSettings) -> None:
    if geometry := settings.value("geometry"):
        window.restoreGeometry(geometry)
    if state := settings.value("windowState"):
        window.restoreState(state)
    for splitter in window.findChildren(QSplitter):
        if splitter.objectName() and (value := settings.value(f"splitter/{splitter.objectName()}")):
            splitter.restoreState(value)

    # Clamp the window into the visible screen space (e.g. monitor unplugged).
    screen = window.screen() or QGuiApplication.primaryScreen()
    if screen is None:
        return
    available = screen.availableGeometry()
    frame = window.frameGeometry()
    if not available.contains(frame):
        window.resize(min(frame.width(), available.width()), min(frame.height(), available.height()))
        window.move(
            max(available.left(), min(frame.left(), available.right() - window.width())),
            max(available.top(), min(frame.top(), available.bottom() - window.height())),
        )


def _save_window_state(window: QMainWindow, settings: QSettings) -> None:
    settings.setValue("geometry", window.saveGeometry())
    settings.setValue("windowState", window.saveState())
    for splitter in window.findChildren(QSplitter):
        if splitter.objectName():
            settings.setValue(f"splitter/{splitter.objectName()}", splitter.saveState())


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.settings = QSettings("Jovan", APP_NAME)
        self.ui = Ui_MainWindow()
        self.ui.setupUi(self)
        _restore_window_state(self, self.settings)

        self.regex_builder = RegexBuilder(main_window=self)
        self.app_icon = QPixmap(str(APP_ICON_FILE))

        self.patterns: list[PatternRule] = []      # active patterns, same order as the list widget
        self.active_profile: str = ""              # profile the active patterns came from
        self._pattern_counter = 0
        self.output_file_path = ""
        self.last_export_directory = str(self.settings.value("last_export_directory", str(Path.home())))
        self._search_worker: SearchWorker | None = None
        self._export_task: ExportTask | None = None
        self.thread_pool = QThreadPool(self)       # used for exports

        self.profiles_path = PROFILES_FILE
        try:
            ensure_library(self.profiles_path, DEFAULT_PROFILES_FILE)
        except OSError as exc:
            QMessageBox.warning(self, "Profiles", f"Could not create {self.profiles_path}:\n{exc}")

        # Results: model → filter/sort proxy → view
        self.results_model = ResultsTableModel(parent=self)
        self.summary_model = ResultsTableModel(parent=self)
        self.proxy_model = QSortFilterProxyModel(self)
        self.proxy_model.setSourceModel(self.results_model)
        self.proxy_model.setFilterKeyColumn(-1)  # all columns
        self.proxy_model.setFilterCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        table = self.ui.table_widget_results
        table.setModel(self.proxy_model)
        table.horizontalHeader().setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        table.setSortingEnabled(True)

        # Debounce timers
        self._filter_timer = QTimer(self, singleShot=True, interval=250)
        self._filter_timer.timeout.connect(self._apply_table_filter)
        self._folder_info_timer = QTimer(self, singleShot=True, interval=400)
        self._folder_info_timer.timeout.connect(self._show_folder_info)

        self._connect_signals()
        self._restore_inputs()
        self._rebuild_profiles_menu()
        self._update_option_states()
        self._set_result_tools_enabled(False)
        self.ui.progress_bar.hide()
        self._update_active_label()
        for signal in (self.proxy_model.rowsInserted, self.proxy_model.rowsRemoved,
                       self.proxy_model.modelReset, self.proxy_model.layoutChanged):
            signal.connect(self._update_results_state)
        self._update_results_state()
        self._apply_style_sheet()

    # ======================================================================
    # Setup
    # ======================================================================

    def _connect_signals(self) -> None:
        ui = self.ui
        ui.actionRegex_101.triggered.connect(lambda: webbrowser.open("https://regex101.com"))
        ui.actionRegex_Cheatsheet.triggered.connect(lambda: webbrowser.open("https://regexlearn.com/cheatsheet"))
        ui.actionOpen_Input_Folder.triggered.connect(
            lambda: self._open_in_file_manager(ui.line_edit_files_folder.text().strip()))
        ui.actionOpen_Output_Folder.triggered.connect(self.on_openOutputFolder)
        ui.actionSave_Profile.triggered.connect(self.on_saveProfile)
        ui.actionEdit_Profiles.triggered.connect(self.on_editProfiles)
        ui.actionImport_Profiles.triggered.connect(self.on_importProfiles)

        # Line edits (debounced: no filesystem / filter work on every keystroke)
        ui.line_edit_files_folder.textChanged.connect(self._folder_info_timer.start)
        ui.line_edit_file_pattern.textChanged.connect(self._folder_info_timer.start)
        ui.line_edit_filter_table_text.textChanged.connect(self._filter_timer.start)
        ui.line_edit_regex.returnPressed.connect(self.on_addPattern)
        ui.line_edit_separator.textChanged.connect(self._validate_separator)
        ui.combobox_font_size_program_output.currentTextChanged.connect(
            lambda size: ui.program_output.setStyleSheet(f"font-size: {size};"))

        # Buttons
        ui.button_browse_folder.clicked.connect(self.on_browseFolder)
        ui.button_string_to_regex.clicked.connect(self.on_convertString)
        ui.button_add_regex_to_list_widget.clicked.connect(self.on_addPattern)
        ui.button_start_search.clicked.connect(self.on_startSearch)
        ui.button_save_profile.clicked.connect(self.on_saveProfile)
        ui.button_regex_pattern_remove_selected.clicked.connect(self.on_removeSelectedPattern)
        ui.button_regex_pattern_remove_all.clicked.connect(self.on_removeAllPatterns)
        ui.button_search_result_export.clicked.connect(self.on_exportResults)
        ui.button_search_result_clear_results.clicked.connect(self.on_clearResults)
        ui.button_clear_program_output.clicked.connect(self.on_clearProgramOutput)
        ui.button_parallel_processing_info.clicked.connect(self.on_parallelProcessingInfo)
        ui.button_count_occurrences.clicked.connect(self.on_countOccurrences)

        # Options
        ui.checkbox_limit_rows.toggled.connect(self._update_option_states)
        ui.checkbox_multiline_search.toggled.connect(self._update_option_states)
        ui.combobox_segmentation_mode.currentTextChanged.connect(self._update_option_states)
        ui.list_widget_regex.header_edited.connect(self._on_pattern_header_edited)

    def _apply_style_sheet(self) -> None:
        try:
            qss = STYLE_FILE.read_text(encoding="utf-8")
        except OSError as exc:
            QMessageBox.critical(self, "Theme load error", f"Failed to load the style sheet: {exc}")
            return
        # Images are referenced relative to the assets folder (works from source and frozen).
        self.setStyleSheet(qss.replace("url(images/", f"url({IMAGES_DIR.as_posix()}/"))

    def _restore_inputs(self) -> None:
        for key, attr in _REMEMBERED_TEXT.items():
            getattr(self.ui, attr).setText(str(self.settings.value(key, "") or ""))
        for key, attr in _REMEMBERED_CHECKS.items():
            getattr(self.ui, attr).setChecked(str(self.settings.value(key, "false")).lower() == "true")
        self.ui.combobox_segmentation_mode.setCurrentText(str(self.settings.value("search/segmentation", "Auto")))
        self._set_row_mode(str(self.settings.value("search/row_mode", "")))

    def _store_inputs(self) -> None:
        for key, attr in _REMEMBERED_TEXT.items():
            self.settings.setValue(key, getattr(self.ui, attr).text())
        for key, attr in _REMEMBERED_CHECKS.items():
            self.settings.setValue(key, getattr(self.ui, attr).isChecked())
        self.settings.setValue("search/segmentation", self.ui.combobox_segmentation_mode.currentText())
        self.settings.setValue("search/row_mode", self.ui.combobox_row_mode.currentData())

    # ======================================================================
    # Generic slots / helpers
    # ======================================================================

    def _status(self, message: str, timeout: int = 5000) -> None:
        self.ui.statusbar.showMessage(message, timeout)

    @Slot(str)
    def _log(self, text: str) -> None:
        self.ui.program_output.append(text)

    @Slot(str, str)
    def _critical(self, title: str, message: str) -> None:
        QMessageBox.critical(self, title, message)

    def _set_row_mode(self, mode: str) -> None:
        index = self.ui.combobox_row_mode.findData(mode)
        self.ui.combobox_row_mode.setCurrentIndex(max(0, index))

    @Slot()
    def _update_option_states(self, *_) -> None:
        ui = self.ui
        whole_file = ui.checkbox_multiline_search.isChecked()
        ui.combobox_segmentation_mode.setEnabled(not whole_file)
        custom = ui.combobox_segmentation_mode.currentText() == CUSTOM_MODE and not whole_file
        ui.line_edit_separator.setEnabled(custom)
        ui.label_separator.setEnabled(custom)
        self._validate_separator()
        limit = ui.checkbox_limit_rows.isChecked()
        ui.spinbox_rows.setEnabled(limit)
        if not limit:
            ui.spinbox_rows.setValue(0)

    @Slot()
    def _validate_separator(self, *_) -> None:
        edit = self.ui.line_edit_separator
        text = edit.text()
        error = regex_error(text) if edit.isEnabled() and text else None
        set_invalid(edit, bool(error))
        edit.setToolTip(error or SEPARATOR_TOOLTIP)

    def _set_result_tools_enabled(self, enabled: bool) -> None:
        ui = self.ui
        for widget in (ui.button_count_occurrences, ui.combobox_count_occurrences, ui.line_edit_filter_table_text,
                       ui.label_filter_text, ui.button_search_result_export, ui.button_search_result_clear_results):
            widget.setEnabled(enabled)

    @Slot()
    def _update_results_state(self, *_) -> None:
        has_columns = self.proxy_model.columnCount() > 0
        self.ui.results_stack.setCurrentWidget(
            self.ui.table_widget_results if has_columns else self.ui.results_empty_state)
        rows = self.proxy_model.rowCount()
        source = self.proxy_model.sourceModel()
        total = source.rowCount() if source else 0
        badge = self.ui.label_result_count
        badge.setText(f"{rows:,} of {total:,}" if rows != total else f"{total:,} rows")
        badge.setVisible(has_columns)

    def _update_active_label(self) -> None:
        text = "Active"
        if self.active_profile:
            text += f" · {self.active_profile}"
        self.ui.label_active_patterns.setText(text)
        self.ui.label_active_patterns.setToolTip(f"Loaded from profile '{self.active_profile}'"
                                                 if self.active_profile else "")

    def _show_folder_info(self) -> None:
        """Show how many files the current folder + file patterns would search."""
        folder_text = self.ui.line_edit_files_folder.text().strip()
        path = Path(folder_text) if folder_text else None
        if path is None or not path.is_dir():
            return
        patterns = self._file_patterns()
        try:
            found: set[Path] = set()
            for pattern in patterns or ["*"]:
                remaining = _FILE_COUNT_CAP + 1 - len(found)
                if remaining <= 0:
                    break
                found.update(itertools.islice(path.glob(pattern), remaining))
        except (ValueError, NotImplementedError, OSError) as exc:
            self._status(f"Invalid file pattern: {exc}", 8000)
            return
        count = f"{_FILE_COUNT_CAP}+" if len(found) > _FILE_COUNT_CAP else str(len(found))
        suffix = f" | Patterns: {', '.join(patterns)}" if patterns else ""
        self._status(f"Selected folder: {path} | Matching entries: {count}{suffix}", 20000)

    def _file_patterns(self) -> list[str]:
        return [p.strip() for p in self.ui.line_edit_file_pattern.text().split(",") if p.strip()]

    def _open_in_file_manager(self, folder: str) -> None:
        if not folder:
            self._status("Please set the folder path first!", 6000)
            return
        path = Path(folder)
        if not path.is_dir():
            self._status(f"Folder does not exist: {path}", 6000)
            return
        try:
            if sys.platform == "win32":
                os.startfile(path)  # noqa: S606 — opens a directory, not a user supplied command
            else:
                subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(path)])
        except Exception as exc:
            self._log(f"Could not open directory in file manager ({type(exc).__name__}): {exc}")

    @staticmethod
    def parallel_worker_count() -> int:
        """Half of the logical CPUs, at least 1."""
        return max(1, (os.cpu_count() or 2) // 2)

    # ======================================================================
    # Active patterns
    # ======================================================================

    def _next_pattern_name(self) -> str:
        existing = {p.name for p in self.patterns}
        while True:
            self._pattern_counter += 1
            name = f"Pattern{self._pattern_counter}"
            if name not in existing:
                return name

    def _append_pattern(self, rule: PatternRule) -> bool:
        if any(p.regex == rule.regex for p in self.patterns):
            return False
        if any(p.name == rule.name for p in self.patterns):
            rule = PatternRule(unique_name(rule.name, {p.name for p in self.patterns}), rule.regex, rule.header)
        self.patterns.append(rule)
        self.ui.list_widget_regex.add_pattern(rule.name, rule.regex, rule.header)
        return True

    def _clear_patterns(self) -> None:
        self.ui.list_widget_regex.clear()
        self.patterns.clear()
        self._pattern_counter = 0
        self.active_profile = ""
        self._update_active_label()

    @Slot(int, str)
    def _on_pattern_header_edited(self, row: int, header: str) -> None:
        if 0 <= row < len(self.patterns):
            self.patterns[row].header = header
            self._status(f"Matches of '{self.patterns[row].name}' go to column '{header or 'Match'}'.")

    @Slot()
    def on_convertString(self) -> None:
        regex = self.regex_builder.build_smart_regex(self.ui.line_edit_string_to_regex.text())
        if not regex:
            QMessageBox.information(self, "Input Warning", "Please enter a valid sample string.")
            return
        regex_input = self.ui.line_edit_regex
        if regex_input.text().strip():
            # Append (concatenate) so a pattern can be built piece by piece.
            regex_input.setText(regex_input.text() + regex)
            self._status("Appended generated regex to the existing pattern.")
        else:
            regex_input.setText(regex)
            self._status(f"Generated Regex: {regex}")

    @Slot()
    def on_addPattern(self) -> None:
        expression = self.ui.line_edit_regex.text().strip()
        if not expression:
            QMessageBox.information(self, "Missing regex pattern", "Please enter a regex pattern in the input field.")
            return
        if (error := regex_error(expression, re.MULTILINE)) is not None:
            QMessageBox.warning(self, "Invalid Regex", f"The pattern is not a valid regular expression:\n\n{error}")
            return
        if not self._append_pattern(PatternRule(self._next_pattern_name(), expression)):
            QMessageBox.information(self, "Duplicate Regex", "This regex pattern already exists in the active list.")
            return
        self.ui.line_edit_regex.clear()
        self._status(f"Added {expression} to the list.")

    @Slot()
    def on_removeSelectedPattern(self) -> None:
        row = self.ui.list_widget_regex.currentRow()
        if 0 <= row < len(self.patterns):
            self.ui.list_widget_regex.takeItem(row)
            rule = self.patterns.pop(row)
            self._status(f"Removed {rule.name} = {rule.regex} from the list.")

    @Slot()
    def on_removeAllPatterns(self) -> None:
        if self.ui.list_widget_regex.count():
            self._clear_patterns()
            self._status("Removed all patterns from the list.")

    # ======================================================================
    # Profiles
    # ======================================================================

    def _load_library(self, quiet: bool = False) -> ProfileLibrary | None:
        try:
            return load_library(self.profiles_path)
        except FileNotFoundError:
            return ProfileLibrary()
        except (OSError, ValueError, TypeError) as exc:
            if not quiet:
                QMessageBox.warning(self, "Profiles", f"Could not read {self.profiles_path}:\n{exc}")
            return None

    def _rebuild_profiles_menu(self) -> None:
        menu = self.ui.menuProfiles
        menu.clear()
        library = self._load_library(quiet=True)
        if library is None:
            broken = menu.addAction(f"{self.profiles_path.name} could not be read — open the editor to fix it")
            broken.setEnabled(False)
        elif not library.profiles:
            empty = menu.addAction("No saved profiles yet")
            empty.setEnabled(False)
        else:
            for profile in library.profiles:
                action = QAction(profile.name, self)
                rows = "block rows" if profile.mode == ROW_MODE_BLOCK else "match rows"
                action.setToolTip(f"{len(profile.rules)} pattern(s) · {profile.segmentation} segmentation · {rows}")
                action.triggered.connect(lambda _checked=False, name=profile.name: self.load_profile(name))
                menu.addAction(action)
        menu.addSeparator()
        menu.addAction(self.ui.actionSave_Profile)
        menu.addAction(self.ui.actionEdit_Profiles)
        menu.addAction(self.ui.actionImport_Profiles)

    def load_profile(self, name: str, library: ProfileLibrary | None = None) -> None:
        library = library or self._load_library()
        profile = library.get(name) if library else None
        if profile is None:
            QMessageBox.warning(self, "Profiles", f"Profile '{name}' was not found.")
            return
        self._apply_profile(profile)

    def _apply_profile(self, profile: Profile) -> None:
        """Load a profile's patterns and search options into the window."""
        invalid = [f"{r.name}: {err}" for r in profile.rules if (err := regex_error(r.regex, re.MULTILINE))]
        if invalid:
            QMessageBox.warning(self, "Invalid Patterns",
                                f"Profile '{profile.name}' contains invalid regular expressions:\n\n"
                                + "\n".join(invalid) + "\n\nFix them in Profiles → Edit Profiles.")
            return

        append = False
        if self.patterns:
            box = QMessageBox(QMessageBox.Icon.Question, "Load Profile",
                              f"Load profile '{profile.name}'.\n\nReplace the {len(self.patterns)} active "
                              "pattern(s), or append to them?", parent=self)
            replace_button = box.addButton("Replace", QMessageBox.ButtonRole.AcceptRole)
            append_button = box.addButton("Append", QMessageBox.ButtonRole.ActionRole)
            box.addButton(QMessageBox.StandardButton.Cancel)
            box.setDefaultButton(replace_button)
            box.exec()
            if box.clickedButton() not in (replace_button, append_button):
                return
            append = box.clickedButton() is append_button

        if not append:
            self._clear_patterns()
            ui = self.ui
            ui.checkbox_multiline_search.setChecked(False)
            ui.combobox_segmentation_mode.setCurrentText(profile.segmentation)
            if profile.separator:
                ui.line_edit_separator.setText(profile.separator)
            self._set_row_mode(profile.mode)
            self.active_profile = profile.name
        added = sum(self._append_pattern(PatternRule(r.name, r.regex, r.header)) for r in profile.rules)
        self._update_active_label()
        self._update_option_states()
        self._status(f"Loaded {added} pattern(s) from profile '{profile.name}'.", 8000)

    def _profile_from_window(self, name: str) -> Profile:
        ui = self.ui
        segmentation = ui.combobox_segmentation_mode.currentText()
        return Profile(
            name=name,
            mode=ui.combobox_row_mode.currentData(),
            segmentation=segmentation,
            separator=ui.line_edit_separator.text().strip(),
            rules=[PatternRule(p.name, p.regex, p.header) for p in self.patterns],
        )

    @Slot()
    def on_saveProfile(self) -> None:
        if not self.patterns:
            QMessageBox.information(self, "Save Profile", "Add at least one pattern first.")
            return
        library = self._load_library()
        if library is None:
            return
        name, accepted = QInputDialog.getText(
            self, "Save Profile", "Profile name (patterns, segmentation, separator and row mode are saved):",
            text=self.active_profile)
        name = name.strip()
        if not accepted or not name:
            return
        if library.get(name) is not None and QMessageBox.question(
                self, "Save Profile", f"Profile '{name}' already exists. Overwrite it?"
        ) != QMessageBox.StandardButton.Yes:
            return
        candidate = library.clone()
        candidate.put(self._profile_from_window(name))
        try:
            save_library(self.profiles_path, candidate)
        except ValueError as exc:
            QMessageBox.warning(self, "Save Profile", f"The profile cannot be saved:\n\n{exc}")
            return
        except OSError as exc:
            QMessageBox.critical(self, "Save Profile", f"Could not write {self.profiles_path}:\n{exc}")
            return
        self.active_profile = name
        self._update_active_label()
        self._rebuild_profiles_menu()
        self._status(f"Saved profile '{name}'.", 6000)

    @Slot()
    def on_editProfiles(self) -> None:
        from gui.dialogs.profile_editor import ProfileEditorDialog
        from gui.dialogs.profile_editor_model import ProfileEditorModel

        model = ProfileEditorModel(self.profiles_path, initial_profile=self.active_profile)
        dialog = ProfileEditorDialog(model, self.settings, parent=self)
        model.saved.connect(lambda _path: self._rebuild_profiles_menu())
        dialog.exec()
        self._rebuild_profiles_menu()
        if dialog.requested_profile:
            self.load_profile(dialog.requested_profile)

    @Slot()
    def on_importProfiles(self) -> None:
        json_path, _ = QFileDialog.getOpenFileName(
            self, "Import Pattern Profiles", str(Path.home()), "JSON Files (*.json)")
        if not json_path:
            return
        try:
            imported = load_library(Path(json_path))
        except Exception as exc:
            QMessageBox.critical(self, "Import Profiles", f"Could not read the file:\n{exc}")
            return
        if not imported.profiles:
            QMessageBox.information(self, "Import Profiles", "The file contains no profiles.")
            return

        all_label = f"All {len(imported.profiles)} profiles"
        choices = imported.names() + ([all_label] if len(imported.profiles) > 1 else [])
        choice, accepted = QInputDialog.getItem(self, "Import Profiles", "Profile to import:", choices, 0, False)
        if not accepted:
            return
        selected = imported.profiles if choice == all_label else [imported.get(choice)]

        library = self._load_library()
        if library is None:
            return
        added: list[Profile] = []
        skipped: list[str] = []
        for profile in selected:
            if ProfileLibrary([profile]).validate():
                skipped.append(profile.name)
                continue
            profile.name = unique_name(profile.name, set(library.names()))
            library.profiles.append(profile)
            added.append(profile)
        if added:
            try:
                save_library(self.profiles_path, library)
            except (OSError, ValueError) as exc:
                QMessageBox.critical(self, "Import Profiles", f"Could not save the profiles:\n{exc}")
                return
            self._rebuild_profiles_menu()
        message = f"Imported {len(added)} profile(s) into {self.profiles_path.name}."
        if skipped:
            message += ("\n\nSkipped (invalid regex or settings — fix them in the source file):\n"
                        + "\n".join(skipped))
        QMessageBox.information(self, "Import Profiles", message)
        if len(added) == 1:
            self._apply_profile(added[0])

    # ======================================================================
    # Search
    # ======================================================================

    def _set_search_running(self, running: bool) -> None:
        ui = self.ui
        ui.button_start_search.setEnabled(True)
        ui.button_start_search.setText("Stop Search" if running else "Start Search")
        ui.progress_bar.setVisible(running)
        for widget in (ui.button_search_result_clear_results, ui.button_count_occurrences,
                       ui.button_regex_pattern_remove_all, ui.button_regex_pattern_remove_selected,
                       ui.options_card, ui.menuProfiles):
            widget.setEnabled(not running)
        self._status("Searching..." if running else "Ready to search.", 0 if running else 5000)

    def _search_options(self) -> SearchOptions | None:
        ui = self.ui
        folder_text = ui.line_edit_files_folder.text().strip()
        folder = Path(folder_text) if folder_text else None
        if folder is None or not folder.is_dir():
            QMessageBox.information(self, "Input Warning", "Please specify a valid folder path.")
            return None
        if not self.patterns:
            QMessageBox.information(self, "Input Warning", "Please add at least one regex pattern or load a profile.")
            return None
        limit = ui.checkbox_limit_rows.isChecked() and ui.spinbox_rows.value() > 0
        options = SearchOptions(
            folder=folder,
            patterns=tuple(PatternDef(p.name, p.regex, p.header) for p in self.patterns),
            file_patterns=tuple(self._file_patterns()),
            segmentation_mode=ui.combobox_segmentation_mode.currentText(),
            separator=ui.line_edit_separator.text().strip(),
            whole_file=ui.checkbox_multiline_search.isChecked(),
            row_mode=ui.combobox_row_mode.currentData(),
            keyword=ui.line_edit_keyword.text(),
            normalize_timestamps=ui.checkbox_normalize_timestamps.isChecked(),
            max_rows=ui.spinbox_rows.value() if limit else 0,
        )
        try:
            prepare_search(options)  # fail fast in the GUI with a clear message
        except PatternError as exc:
            QMessageBox.warning(self, "Regex Error", str(exc))
            return None
        except ValueError as exc:
            QMessageBox.warning(self, "Search Options", str(exc))
            return None
        return options

    @Slot()
    def on_startSearch(self) -> None:
        # The button doubles as "Stop Search" while a search runs.
        if self._search_worker is not None:
            self._search_worker.cancel()
            self.ui.button_start_search.setEnabled(False)
            self.ui.button_start_search.setText("Stopping...")
            return

        options = self._search_options()
        if options is None:
            return
        workers = self.parallel_worker_count() if self.ui.checkbox_enable_parallel_processing.isChecked() else 1

        self._clear_results_view()
        self.ui.program_output.clear()
        how = "whole-file" if options.whole_file else f"{options.segmentation_mode} segmentation"
        rows = "one row per event block" if options.row_mode == ROW_MODE_BLOCK else "one row per match"
        extra = f", keyword '{options.keyword.strip()}'" if options.keyword.strip() else ""
        self._log(f"Starting search ({'parallel, ' + str(workers) + ' processes' if workers > 1 else 'sequential'}, "
                  f"{how}, {rows}{extra})...")

        worker = SearchWorker(options, workers=workers, parent=self)
        worker.schema_ready.connect(self._on_search_schema)
        worker.rows_ready.connect(self.results_model.append_rows)
        worker.progress_changed.connect(self.ui.progress_bar.setValue)
        worker.log_message.connect(self._log)
        worker.search_failed.connect(self._critical)
        worker.search_completed.connect(self._on_search_completed)
        worker.finished.connect(self._on_search_thread_finished)  # QThread.finished: run() has returned
        self._search_worker = worker
        self._set_search_running(True)
        worker.start()

    @Slot(list)
    def _on_search_schema(self, columns: list) -> None:
        self.proxy_model.setSourceModel(self.results_model)
        self.results_model.reset(columns)

    @Slot(dict)
    def _on_search_completed(self, summary: dict) -> None:
        rows = self.results_model.rowCount()
        if summary:
            state = "cancelled" if summary.get("cancelled") else "finished"
            self._log(f"Search {state}: {summary.get('searched_files', 0)}/{summary.get('total_files', 0)} files, "
                      f"{rows} rows, {summary.get('failed_files', 0)} unreadable, "
                      f"{summary.get('elapsed', 0):.2f}s.")
        if rows:
            self.ui.table_widget_results.resizeColumnsToContents()
            self.ui.combobox_count_occurrences.clear()
            self.ui.combobox_count_occurrences.addItems(self.results_model.columns())
            self._set_result_tools_enabled(True)
        elif summary and not summary.get("cancelled"):
            self._log("No matches found. Tip: patterns spanning several lines need 'Whole-file search' "
                      "or a matching segmentation mode; check the keyword filter.")
            QMessageBox.information(self, "Search Complete", "No matches found.")

    @Slot()
    def _on_search_thread_finished(self) -> None:
        worker = self._search_worker
        self._search_worker = None
        if worker is not None:
            worker.deleteLater()
        self.ui.progress_bar.setValue(0)
        self._set_search_running(False)
        self._set_result_tools_enabled(self.results_model.rowCount() > 0)

    # ======================================================================
    # Results table
    # ======================================================================

    def _clear_results_view(self) -> None:
        ui = self.ui
        with_blocked = ui.line_edit_filter_table_text.blockSignals(True)
        ui.line_edit_filter_table_text.clear()
        ui.line_edit_filter_table_text.blockSignals(with_blocked)
        self.proxy_model.setFilterFixedString("")
        ui.table_widget_results.horizontalHeader().setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        self.proxy_model.sort(-1)
        self.proxy_model.setSourceModel(self.results_model)
        self.results_model.reset()
        self.summary_model.reset()
        ui.combobox_count_occurrences.clear()
        self._set_result_tools_enabled(False)

    @Slot()
    def _apply_table_filter(self) -> None:
        self.proxy_model.setFilterFixedString(self.ui.line_edit_filter_table_text.text().strip())

    @Slot()
    def on_clearResults(self) -> None:
        self._clear_results_view()
        self._status("Cleared results table!")

    @Slot()
    def on_countOccurrences(self) -> None:
        if not self.results_model.rowCount():
            QMessageBox.warning(self, "No Data", "No search results available to count.")
            return
        key_field = self.ui.combobox_count_occurrences.currentText()
        if not key_field:
            QMessageBox.information(self, "Input Warning", "Please select a column to count.")
            return
        columns, summary = count_occurrences_by_key(self.results_model.rows(), key_field)
        if not summary:
            QMessageBox.information(self, "No Data", f"No values found in column '{key_field}'.")
            return
        self.summary_model.reset(columns, summary)
        self.proxy_model.setSourceModel(self.summary_model)
        self.ui.table_widget_results.resizeColumnsToContents()
        self._status(f"Showing occurrence counts for '{key_field}'. Start a new search or clear to return.", 8000)

    def _visible_snapshot(self) -> tuple[list[str], list[dict]]:
        """Rows exactly as shown (filtered + sorted), taken on the GUI thread."""
        source: ResultsTableModel = self.proxy_model.sourceModel()
        columns = source.columns()
        proxy = self.proxy_model
        if proxy.rowCount() == source.rowCount() and proxy.sortColumn() < 0:
            return columns, source.rows()
        return columns, [source.row_at(proxy.mapToSource(proxy.index(r, 0)).row()) for r in range(proxy.rowCount())]

    @Slot()
    def on_exportResults(self) -> None:
        if self._export_task is not None:
            QMessageBox.information(self, "Export", "An export is already running.")
            return
        columns, rows = self._visible_snapshot()
        if not rows:
            QMessageBox.information(self, "Export Information", "No results to export.")
            return

        default_dir = self.last_export_directory if Path(self.last_export_directory).is_dir() else str(Path.home())
        default_name = f"{self.active_profile or 'Regex_Search'}_Result.xlsx"
        file_path, selected_filter = QFileDialog.getSaveFileName(
            self, "Export Result", str(Path(default_dir) / default_name),
            ";;".join((EXPORT_FILTER_XLSX, EXPORT_FILTER_CSV, EXPORT_FILTER_CSV_SEMI)))
        if not file_path:
            self._status("Export cancelled by user.")
            return

        if selected_filter == EXPORT_FILTER_CSV_SEMI:
            delimiter: str | None = ";"
        elif selected_filter == EXPORT_FILTER_CSV or file_path.lower().endswith(".csv"):
            delimiter = ","
        else:
            delimiter = None

        self.output_file_path = file_path
        self.last_export_directory = str(Path(file_path).parent)
        self.settings.setValue("last_export_directory", self.last_export_directory)

        task = ExportTask(file_path, columns, rows, delimiter)
        task.signals.status.connect(self._status)
        task.signals.failed.connect(self._critical)
        task.signals.failed.connect(self._on_export_done)
        task.signals.succeeded.connect(self._on_export_succeeded)
        self._export_task = task
        self.ui.button_search_result_export.setEnabled(False)
        self.thread_pool.start(task)

    @Slot(str)
    def _on_export_succeeded(self, path: str) -> None:
        self.output_file_path = path
        self._on_export_done()
        box = QMessageBox(self)
        if not self.app_icon.isNull():
            box.setIconPixmap(self.app_icon.scaled(64, 64, Qt.AspectRatioMode.KeepAspectRatio,
                                                   Qt.TransformationMode.SmoothTransformation))
        box.setWindowTitle("Export Successful")
        box.setText("Result exported successfully!")
        box.setInformativeText(f"File saved to:\n{path}")
        open_folder = box.addButton("Open Folder", QMessageBox.ButtonRole.ActionRole)
        open_file = box.addButton("Open File", QMessageBox.ButtonRole.ActionRole)
        box.setDefaultButton(box.addButton(QMessageBox.StandardButton.Ok))
        box.exec()
        if box.clickedButton() is open_folder:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(path).parent)))
        elif box.clickedButton() is open_file:
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    @Slot()
    def _on_export_done(self, *_) -> None:
        self._export_task = None
        self.ui.button_search_result_export.setEnabled(self.results_model.rowCount() > 0)

    # ======================================================================
    # Misc
    # ======================================================================

    @Slot()
    def on_browseFolder(self) -> None:
        edit = self.ui.line_edit_files_folder
        folder = QFileDialog.getExistingDirectory(
            self, "Select Folder", edit.text().strip(),
            QFileDialog.Option.ShowDirsOnly | QFileDialog.Option.DontResolveSymlinks)
        if folder:
            edit.setText(folder)

    @Slot()
    def on_openOutputFolder(self) -> None:
        path = Path(self.output_file_path) if self.output_file_path else None
        self._open_in_file_manager(str(path.parent) if path and path.exists() else "")

    @Slot()
    def on_clearProgramOutput(self) -> None:
        if self.ui.program_output.toPlainText():
            self.ui.program_output.clear()
            self._status("Output cleared!")

    @Slot()
    def on_parallelProcessingInfo(self) -> None:
        QMessageBox.information(
            self, "Parallel Processing Information",
            "Searches always run in a separate worker process, so the window stays responsive "
            "and 'Stop Search' works even if a pattern gets stuck (catastrophic backtracking).\n\n"
            f"With parallel processing enabled, files are searched by {self.parallel_worker_count()} "
            "processes at once (half of your CPU cores). This speeds up searches over many files "
            "but uses more CPU and memory. Results are still returned in file order.")

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        worker = self._search_worker
        if worker is not None and worker.isRunning():
            reply = QMessageBox.question(
                self, "Exit Confirmation", "A search is still running. Stop it and exit?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
            if reply != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            worker.cancel()
            worker.wait(10_000)

        # Let a running export finish writing its file.
        if self.thread_pool.activeThreadCount():
            self._status("Waiting for export to finish...", 0)
            self.thread_pool.waitForDone(30_000)

        self._store_inputs()
        _save_window_state(self, self.settings)
        super().closeEvent(event)

