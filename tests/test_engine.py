"""Search engine: row modes, custom separator, keyword filter, timestamps, encodings."""
from __future__ import annotations

from pathlib import Path

import pytest

from core.search.engine import (
    PatternDef,
    PatternError,
    SearchOptions,
    build_schema,
    prepare_search,
    run_search,
)

LOBSTER_LOG = (
    "12:00:01 SYSTEM:DATABASE exception on sql statement: SELECT 1\n"
    "java.sql.SQLException: boom\n"
    "    at foo.Bar(Bar.java:1)\n"
    "Caused by: java.net.SocketException: reset\n"
    "12:00:02 NORMAL all good\n"
    "12:00:03 SYSTEM:DATABASE exception on sql statement: SELECT 2\n"
    "java.sql.SQLException: again\n"
)


def _search(folder: Path, processes: bool = False, **kwargs) -> tuple[list[str], list[dict], object]:
    columns: list[str] = []
    rows: list[dict] = []
    options = SearchOptions(folder=folder, **kwargs)
    summary = run_search(
        options,
        on_schema=columns.extend,
        on_rows=rows.extend,
        on_progress=lambda done, total: None,
        on_log=lambda text: None,
        should_stop=lambda: False,
        use_processes=processes,
    )
    return columns, rows, summary


@pytest.fixture
def logs(tmp_path: Path) -> Path:
    (tmp_path / "2026_03_30_server.log").write_text(LOBSTER_LOG, encoding="utf-8")
    return tmp_path


SQL = PatternDef("sql", r"statement:\s*(?P<sql>.+)")
ERROR = PatternDef("error", r"java\.sql\.\w+:\s*(?P<error>.+)")
CAUSE = PatternDef("cause", r"Caused by:\s*(?P<cause>.+)")


def test_match_mode_one_row_per_match(logs: Path) -> None:
    columns, rows, _ = _search(logs, patterns=(SQL, ERROR), segmentation_mode="Timestamp")
    assert columns == ["File", "Line", "Column", "Pattern", "sql", "error"]
    assert [(r["Pattern"], r["Line"]) for r in rows] == [("sql", 1), ("error", 2), ("sql", 6), ("error", 7)]


def test_block_mode_merges_patterns_into_one_row(logs: Path) -> None:
    columns, rows, _ = _search(logs, patterns=(SQL, ERROR, CAUSE), segmentation_mode="Timestamp", row_mode="block")
    assert columns == ["File", "Line", "Pattern", "sql", "error", "cause"]
    assert len(rows) == 2
    assert rows[0] == {
        "File": "2026_03_30_server.log", "Line": 1, "Pattern": "sql, error, cause",
        "sql": "SELECT 1", "error": "boom", "cause": "java.net.SocketException: reset",
    }
    assert rows[1]["Line"] == 6 and "cause" not in rows[1]


def test_block_mode_first_non_empty_value_wins(logs: Path) -> None:
    first = PatternDef("first", r"(?P<word>SELECT \d)")
    second = PatternDef("second", r"(?P<word>java\.\w+)")
    _, rows, _ = _search(logs, patterns=(first, second), segmentation_mode="Timestamp", row_mode="block")
    assert rows[0]["word"] == "SELECT 1"


def test_custom_separator_groups_become_columns(logs: Path) -> None:
    columns, rows, _ = _search(
        logs, patterns=(ERROR,), segmentation_mode="Custom",
        separator=r"^(?P<time>\d{2}:\d{2}:\d{2})", row_mode="block")
    assert columns == ["File", "Line", "Pattern", "time", "error"]
    assert [(r["time"], r["error"]) for r in rows] == [("12:00:01", "boom"), ("12:00:03", "again")]


def test_custom_separator_with_jasper_style_boundary(tmp_path: Path) -> None:
    (tmp_path / "access.log").write_text(
        '1.2.3.4 - - [01/May/2024:12:00:00 +0200] "GET /a HTTP/1.1" 200\n'
        "  continuation line\n"
        '1.2.3.4 - - [01/May/2024:12:00:05 +0200] "GET /b HTTP/1.1" 404\n', encoding="utf-8")
    _, rows, _ = _search(
        tmp_path, patterns=(PatternDef("path", r'"GET (?P<path>\S+)'),), segmentation_mode="Custom",
        separator=r"^.*?\[(?P<time>\d{2}/\w{3}/\d{4}:\d{2}:\d{2}:\d{2})", row_mode="block")
    assert [(r["time"], r["path"], r["Line"]) for r in rows] == [
        ("01/May/2024:12:00:00", "/a", 1), ("01/May/2024:12:00:05", "/b", 3)]


def test_custom_without_separator_is_rejected(logs: Path) -> None:
    with pytest.raises(ValueError, match="separator"):
        prepare_search(SearchOptions(folder=logs, patterns=(SQL,), segmentation_mode="Custom"))
    with pytest.raises(PatternError):
        prepare_search(SearchOptions(folder=logs, patterns=(SQL,), segmentation_mode="Custom", separator="("))


def test_keyword_prefilter_skips_blocks(logs: Path) -> None:
    _, rows, _ = _search(logs, patterns=(ERROR,), segmentation_mode="Timestamp", keyword="select 2")
    assert [r["error"] for r in rows] == ["again"]


def test_normalized_timestamp_uses_filename_date(logs: Path) -> None:
    columns, rows, _ = _search(
        logs, patterns=(ERROR,), segmentation_mode="Custom", separator=r"^(?P<time>\d{2}:\d{2}:\d{2})",
        row_mode="block", normalize_timestamps=True)
    assert columns[-1] == "DateTime"
    assert [r["DateTime"] for r in rows] == ["2026-03-30 12:00:01", "2026-03-30 12:00:03"]


def test_datetime_group_is_renamed_only_when_normalizing(logs: Path) -> None:
    pattern = (PatternDef("p", r"(?P<DateTime>\d{2}:\d{2}:\d{2})"),)
    plain = prepare_search(SearchOptions(folder=logs, patterns=pattern))
    assert "DateTime" in build_schema(plain)
    normalized = prepare_search(SearchOptions(folder=logs, patterns=pattern, normalize_timestamps=True))
    assert "DateTime (group)" in build_schema(normalized)


def test_latin1_file_does_not_crash(tmp_path: Path) -> None:
    (tmp_path / "a.log").write_bytes("Größe=12\n".encode("latin-1"))
    _, rows, summary = _search(tmp_path, patterns=(PatternDef("p", r"=(?P<n>\d+)"),))
    assert rows[0]["n"] == "12" and summary.failed_files == 0


def test_process_pool_matches_in_process_results(logs: Path) -> None:
    (logs / "second.log").write_text(LOBSTER_LOG, encoding="utf-8")
    kwargs = dict(patterns=(SQL, ERROR, CAUSE), segmentation_mode="Custom",
                  separator=r"^(?P<time>\d{2}:\d{2}:\d{2})", row_mode="block", keyword="sql")
    in_process = _search(logs, processes=False, **kwargs)[1]
    pooled = _search(logs, processes=True, **kwargs)[1]
    assert pooled == in_process and len(pooled) == 4
