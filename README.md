# MatchaRegex – Log File Search & Analysis

MatchaRegex is a desktop application for searching log files with regular expressions and turning the matches into clean tabular data. Named capture groups become table columns, and results can be filtered, counted and exported to Excel or CSV. The UI is built with PySide6.

This version merges **MatchaRegex** (search engine, UI) and **Glint / LogAnalyzer** (curated pattern profiles, block-merge rows, custom event separators, keyword filter, timestamp normalisation, profile editor) into one app.

![app-logo](docs/images/matcha-latte-logo.png)

## Features

- **Folder & file patterns** – search a folder with comma-separated glob patterns (`*.log, *.txt`, recursive `**/*.log`). Without a pattern, every file in the folder is searched. Binary files are skipped automatically.
- **Named groups → columns** – `(?P<user>\w+)` becomes a `user` column. Groups named like a metadata column (`File`, `Line`, …) are renamed (`File (group)`), so nothing is overwritten.
- **Segmentation** – decides which text a pattern sees at once:
  - `Line` – every line on its own.
  - `Timestamp` – multi-line log entries starting with a date or time (`12:00:00`, `2024-05-01 12:00:00`, `01.05.2024`, `[2024-05-01T12:00:00]`, `May  1 12:00:00`, `01/May/2024:12:00:00`). Indented lines always continue the current entry.
  - `Exception` – Java/Python exception headers with their stack trace.
  - `Custom` – a new entry starts at every line matching your **separator regex**, e.g. `^.*?\[(?P<time>\d{2}/\w{3}/\d{4}:…)` for Jasper access logs. Named groups of the separator become columns of every row of that entry.
  - `Auto` – detected from the first 100 lines of each file.
- **Row modes**
  - *One row per match* – every match of every pattern is a row with `File`, `Line`, `Column`, `Pattern`.
  - *One row per event block* – all patterns are combined into **one record per log entry**; for each column the first non-empty value wins (separator groups first, then patterns in list order). Ideal for multi-line Lobster/Jasper errors: SQL statement, error and `Caused by` end up in one row.
- **Keyword pre-filter** – entries that don't contain the keyword (case-insensitive) are skipped before any regex runs.
- **Normalised timestamps** – optional `DateTime` column (`YYYY-MM-DD HH:MM:SS`) from a group named `time`, `timestamp`, `datetime` or `date`. A bare time gets its date from the file name (`2026_03_30.log`) or the file's modification date. English and German month names are understood.
- **Multiline search** – searches each file as a whole, so patterns can span any number of lines (files over 256 MB fall back to segments).
- **Robust reading** – UTF-8, UTF-8/UTF-16 with BOM, latin-1 fallback. An unreadable file is reported in the output and the search continues.
- **Live results & Stop** – matches appear while the search runs. Searches run in separate worker processes, so the window stays responsive and *Stop Search* works even if a pattern gets stuck in catastrophic backtracking.
- **Parallel processing** – optionally search with multiple processes (half of the CPU cores). Results still arrive in file order.
- **Row limit, filter, sort, count occurrences.**
- **Export** – Excel (`.xlsx`, formatted table) or CSV (comma or semicolon, UTF-8 with BOM). Exports contain exactly the filtered and sorted rows you see. Values are written as text (IDs like `00123` keep their zeros) and never turned into Excel formulas.
- **Regex builder** – generate a regex from a sample string (IP, email, date, UUID, URL, …).
- **Pattern profiles** – load, save, import and edit named pattern sets together with their search settings (see below).

## Getting Started

Requires Python 3.13+ and [uv](https://docs.astral.sh/uv/).

```sh
uv sync
uv run src/main.py
```

Without uv: `python -m venv .venv`, activate it, `pip install pyside6-essentials xlsxwriter`, then `python src/main.py`.

Run the tests with `uv run pytest`.

### Keyboard shortcuts

| Shortcut | Action |
| --- | --- |
| `F5` / `Ctrl+Enter` | Start / stop search |
| `Ctrl+O` | Browse folder |
| `Ctrl+L` | Focus regex input (`Enter` adds the pattern) |
| `Ctrl+F` | Filter results |
| `Ctrl+E` | Export |
| `Ctrl+P` | Edit profiles |
| `Ctrl+Shift+S` | Save active patterns as profile |
| `Del` | Remove selected pattern |

Window size, splitter positions, the last folder, file patterns and search options are remembered.

## Pattern Profiles

A profile is a named set of patterns **plus** the settings they need (segmentation, separator, row mode). All profiles live in one JSON file, created on first start from the bundled [`src/patterns/default_profiles.json`](src/patterns/default_profiles.json) (Glint's curated Lobster/Jasper/HTTP patterns and the old MatchaRegex presets):

- **Normally** in your user folder: `%APPDATA%\MatchaRegex\profiles.json` on Windows (`~/.config/MatchaRegex/` on Linux, `~/Library/Application Support/MatchaRegex/` on macOS). Rebuilding or replacing the app never touches it, and the app works from a read-only install location.
- **Portable mode**: if `config/profiles.json` exists next to the app (`src/config/` when running from source, or a build made with `-IncludeConfig`), that file is used instead.

Delete your library file to reset it to the defaults on the next start.

- **Profiles menu** – click a profile to load it (replace or append to the active patterns).
- **Save Active Patterns as Profile…** – stores the active list and the current options.
- **Edit Profiles (JSON)…** – a form-based editor for the JSON file: add, duplicate, rename, reorder; live regex validation with error markers; preview of the columns a profile produces; Revert, Reload, *Open JSON* in your text editor, *Load into Search*. Saving is atomic, keeps a `.bak`, and refuses to silently overwrite a file that was changed on disk in the meantime.
- **Import Profiles from JSON…** – copies profiles from another file into your library.

### Format

```json
{
  "lobster_sql_errors": {
    "mode": "block",
    "base": {
      "segmentation": "Custom",
      "separator": "^(?P<time>\\d{2}:\\d{2}:\\d{2})"
    },
    "patterns": {
      "sql": "(?s)exception on sql statement:\\s*(?P<sql_query>.+?)\\s*\\(transformed to",
      "cause": "Caused by:\\s*(?P<caused_by>[^\\n]*)",
      "socket": { "regex": "Connection reset by peer", "header": "Error" }
    }
  }
}
```

| Key | Meaning |
| --- | --- |
| `mode` | `match` (one row per match) or `block` (one merged row per event block) |
| `base.segmentation` | `Auto`, `Timestamp`, `Exception`, `Line` or `Custom` |
| `base.separator` | Separator regex for `Custom` segmentation |
| `patterns` | Name → regex, or `{"regex", "header"}`. `header` names the column for a pattern without named groups (default `Match`). Order matters in block mode. |

Patterns are compiled with `MULTILINE`; start a pattern with `(?s)` to let `.` match line breaks. Unknown keys are preserved when the editor saves.

The importer also reads the old formats:

| Old format | Becomes |
| --- | --- |
| Glint `patterns.json` (`base.separator` + `patterns`, no `mode`) | block mode, `Custom` segmentation; patterns get `(?s)` because Glint compiled with `DOTALL` |
| MatchaRegex profile JSON (`base_patterns` / `profiles`) | match mode, `Auto`; every string whose key contains `pattern` |
| MatchaRegex `config.json` presets (`custom_regex_autofill`) | match mode, `Auto`, one profile per preset |

## Building a Standalone Executable (Windows)

```powershell
.\build.ps1 -Clean
```

The result is `build\main.dist\MatchaRegex.exe`; distribute the whole `main.dist` folder. Options: `-Clean`, `-IncludeConfig` (ship your local `src\config\profiles.json`; the build then runs in portable mode), `-Console` (keep a console window for debugging).

## Project Structure

```text
src/
├── main.py                     # Entry point
├── app_paths.py                # File locations (source and compiled build)
├── patterns/default_profiles.json
├── core/                       # Pure Python, no Qt
│   ├── search/engine.py        # Search engine (worker processes, row modes, schema)
│   ├── search/segmenters.py    # Streaming Line/Timestamp/Exception/Custom segmentation
│   ├── search/timestamp.py     # DateTime normalisation
│   ├── patterns/profiles.py    # Profile JSON format, validation, legacy import, atomic save
│   ├── patterns/regex_builder.py
│   ├── analysis/               # Count occurrences
│   └── export/writers.py       # CSV / Excel writers
└── gui/
    ├── main_window.py          # Behaviour
    ├── main_window_ui.py       # Layout (built in code)
    ├── dialogs/                # Profile editor (dialog + model)
    ├── workers.py              # Search thread, export task
    ├── results_model.py, pattern_list_widget.py, widgets.py
    └── assets/                 # Style sheet, images, icon
tests/                          # pytest (engine, profiles, timestamps, editor, window smoke tests)
```

## Acknowledgements

- [PySide6](https://www.qt.io/qt-for-python)
- [XlsxWriter](https://xlsxwriter.readthedocs.io/)
- [Nuitka](https://nuitka.net/)
- [Regex101](https://regex101.com/)
- [RegexLearn Cheatsheet](https://regexlearn.com/cheatsheet)
