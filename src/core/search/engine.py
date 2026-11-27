"""
Regex search engine.

Pure Python — deliberately **no Qt imports** — so that it can run
inside worker *processes*.  Files are searched in a ``ProcessPoolExecutor``:

* Python's ``re`` module holds the GIL while matching, so threads give no real
  parallelism and a catastrophic-backtracking pattern in a thread would freeze
  the whole GUI.  A process can be terminated, so "Stop" always works.
* ``workers=1`` is the sequential mode, ``workers>1`` the parallel mode.

Every result row follows one locked schema (see :func:`build_schema`) so that
the table, CSV and Excel output can never drift out of alignment.

Row modes
---------
``match`` (default)
    One row per regex match, with ``File``/``Line``/``Column``/``Pattern``.
``block``
    One merged row per event block: every pattern is searched once in the
    block and the first non-empty value of each column wins, so several
    patterns can contribute to one record (e.g. a multi-line Lobster/Jasper
    error with its ``Caused by``). Rows have ``File``/``Line``/``Pattern``.

With ``Custom`` segmentation the separator regex's named groups (e.g. a
``(?P<time>…)`` at the start of each event) become extra columns of every row
of that block.
"""
from __future__ import annotations

import codecs
import multiprocessing
import re
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, Future, ProcessPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable

from core.search.segmenters import CUSTOM_MODE, iter_blocks
from core.search.timestamp import NORMALIZED_COLUMN, add_normalized_timestamp, fallback_date

# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

BASE_COLUMNS: tuple[str, ...] = ("File", "Line", "Column", "Pattern")
BLOCK_BASE_COLUMNS: tuple[str, ...] = ("File", "Line", "Pattern")
MATCH_COLUMN = "Match"
_RESERVED = frozenset(c.lower() for c in (*BASE_COLUMNS, MATCH_COLUMN))

ROW_MODE_MATCH = "match"
ROW_MODE_BLOCK = "block"
ROW_MODES: tuple[str, ...] = (ROW_MODE_MATCH, ROW_MODE_BLOCK)

# ---------------------------------------------------------------------------
# Tuning
# ---------------------------------------------------------------------------

SNIFF_SIZE = 64 * 1024                        # bytes used for encoding detection
WHOLE_FILE_MAX_BYTES = 256 * 1024 * 1024      # larger files fall back to segments
_LINE_BREAKS = re.compile(r"\r\n|\r|\n")

RowDict = dict[str, Any]


class PatternError(ValueError):
    """Raised when a user supplied regex does not compile."""

    def __init__(self, name: str, message: str):
        super().__init__(f"Invalid regex pattern '{name}': {message}")
        self.pattern_name = name


@dataclass(frozen=True, slots=True)
class PatternDef:
    """Picklable pattern definition sent to worker processes."""
    name: str
    expression: str
    header: str = ""      # column header for patterns *without* named groups ("" → "Match")


@dataclass(frozen=True, slots=True)
class CompiledPattern:
    name: str
    regex: re.Pattern
    group_columns: tuple[tuple[str, str], ...]   # (group name, column name)
    match_column: str = MATCH_COLUMN               # used when there are no named groups


@dataclass(frozen=True, slots=True)
class SearchOptions:
    """Everything a search needs. Frozen and hashable, so workers can cache on it."""
    folder: Path
    patterns: tuple[PatternDef, ...]
    file_patterns: tuple[str, ...] = ()
    segmentation_mode: str = "Auto"
    separator: str = ""               # boundary regex for segmentation_mode == "Custom"
    whole_file: bool = False          # "multiline" search: one block per file
    row_mode: str = ROW_MODE_MATCH    # "match" or "block"
    keyword: str = ""                 # case-insensitive; blocks without it are skipped
    normalize_timestamps: bool = False
    max_rows: int = 0                 # 0 = unlimited


@dataclass(frozen=True, slots=True)
class PreparedSearch:
    """Compiled form of :class:`SearchOptions` (built once per process)."""
    patterns: tuple[CompiledPattern, ...]
    separator: re.Pattern | None
    separator_columns: tuple[tuple[str, str], ...]
    keyword: re.Pattern | None
    row_mode: str
    normalize_timestamps: bool


@dataclass(slots=True)
class FileResult:
    file_label: str
    rows: list[RowDict] = field(default_factory=list)
    error: str | None = None
    note: str | None = None


@dataclass(slots=True)
class SearchSummary:
    total_files: int = 0
    searched_files: int = 0
    total_rows: int = 0
    failed_files: int = 0
    cancelled: bool = False
    limit_reached: bool = False
    elapsed: float = 0.0


# ---------------------------------------------------------------------------
# Pattern compilation
# ---------------------------------------------------------------------------

def _column_for_group(group: str, reserved: frozenset[str] = _RESERVED) -> str:
    """Avoid named groups overwriting metadata columns (``File``, ``Line`` ...)."""
    return f"{group} (group)" if group.lower() in reserved else group


def match_column_for(header: str, reserved: frozenset[str] = _RESERVED) -> str:
    """Column for the full match of a pattern without named groups."""
    header = (header or "").strip()
    if not header or header == MATCH_COLUMN:
        return MATCH_COLUMN
    return _column_for_group(header, reserved)


def compile_patterns(
    patterns: Iterable[PatternDef],
    reserved: frozenset[str] = _RESERVED,
) -> list[CompiledPattern]:
    """Compile once, before any file is touched. Raises :class:`PatternError`."""
    compiled: list[CompiledPattern] = []
    for spec in patterns:
        try:
            regex = re.compile(spec.expression, re.MULTILINE)
        except re.error as exc:
            raise PatternError(spec.name, str(exc)) from exc
        groups = tuple((g, _column_for_group(g, reserved)) for g in regex.groupindex)
        compiled.append(CompiledPattern(spec.name, regex, groups, match_column_for(spec.header, reserved)))
    return compiled


def prepare_search(options: SearchOptions) -> PreparedSearch:
    """Validate and compile ``options``. Raises :class:`PatternError` / ``ValueError``."""
    if options.row_mode not in ROW_MODES:
        raise ValueError(f"Unknown row mode '{options.row_mode}' (expected one of {', '.join(ROW_MODES)}).")
    reserved = _RESERVED | {NORMALIZED_COLUMN.lower()} if options.normalize_timestamps else _RESERVED

    separator = None
    separator_columns: tuple[tuple[str, str], ...] = ()
    if options.segmentation_mode == CUSTOM_MODE and not options.whole_file:
        if not options.separator.strip():
            raise ValueError("Custom segmentation needs an event separator regex.")
        try:
            separator = re.compile(options.separator)
        except re.error as exc:
            raise PatternError("Event separator", str(exc)) from exc
        separator_columns = tuple((g, _column_for_group(g, reserved)) for g in separator.groupindex)

    keyword = re.compile(re.escape(options.keyword.strip()), re.IGNORECASE) if options.keyword.strip() else None
    return PreparedSearch(
        patterns=tuple(compile_patterns(options.patterns, reserved)),
        separator=separator,
        separator_columns=separator_columns,
        keyword=keyword,
        row_mode=options.row_mode,
        normalize_timestamps=options.normalize_timestamps,
    )


def build_schema(prepared: PreparedSearch) -> list[str]:
    """
    Locked column order: metadata columns, separator groups, then named groups /
    custom headers in pattern order, then ``Match`` if any pattern without named
    groups has no custom header, then ``DateTime`` when timestamps are normalised.
    """
    base = BLOCK_BASE_COLUMNS if prepared.row_mode == ROW_MODE_BLOCK else BASE_COLUMNS
    columns: list[str] = list(base)
    seen = set(columns)

    def add(column: str) -> None:
        if column not in seen:
            seen.add(column)
            columns.append(column)

    for _group, column in prepared.separator_columns:
        add(column)
    needs_match = False
    for cp in prepared.patterns:
        if cp.group_columns:
            for _group, column in cp.group_columns:
                add(column)
        elif cp.match_column == MATCH_COLUMN:
            needs_match = True
        else:
            add(cp.match_column)
    if needs_match:
        add(MATCH_COLUMN)
    if prepared.normalize_timestamps:
        add(NORMALIZED_COLUMN)
    return columns


@lru_cache(maxsize=8)
def _prepare_cached(options: SearchOptions) -> PreparedSearch:
    """Per-process cache so worker processes compile each search once."""
    return prepare_search(options)


# ---------------------------------------------------------------------------
# File discovery
# ---------------------------------------------------------------------------

def collect_files(folder: Path, file_patterns: Iterable[str]) -> list[Path]:
    """
    Resolve glob patterns relative to ``folder`` (``*.log``, ``**/*.txt`` ...).
    Without patterns every file in the folder is used (also files without an
    extension). Returns a stable, sorted list.
    """
    folder = Path(folder)
    if not folder.is_dir():
        raise ValueError(f"Target folder does not exist: {folder}")

    patterns = [p.strip() for p in file_patterns if p and p.strip()] or ["*"]
    found: set[Path] = set()
    for pattern in patterns:
        try:
            candidates = list(folder.glob(pattern))
        except (ValueError, NotImplementedError) as exc:
            raise ValueError(f"Invalid file pattern '{pattern}': {exc}") from exc
        for candidate in candidates:
            try:
                if candidate.is_file():
                    found.add(candidate)
            except OSError:
                continue
    return sorted(found, key=lambda p: str(p).lower())


def file_label(path: Path, folder: Path) -> str:
    """Path relative to the search folder (unique even for ``**`` patterns)."""
    try:
        return path.relative_to(folder).as_posix()
    except ValueError:
        return path.name


# ---------------------------------------------------------------------------
# Reading / decoding
# ---------------------------------------------------------------------------

def detect_encoding(sample: bytes, truncated: bool) -> str | None:
    """
    Return the encoding to read a file with, or ``None`` for binary files.
    Order: BOM → UTF-8 (strict check on the sample) → latin-1 (never fails).
    """
    if sample.startswith(codecs.BOM_UTF8):
        return "utf-8-sig"
    if sample.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return "utf-16"
    if b"\x00" in sample:
        return None
    try:
        sample.decode("utf-8")
        return "utf-8"
    except UnicodeDecodeError as exc:
        # A multi-byte character cut in half at the end of the sample is fine.
        if truncated and exc.start >= len(sample) - 3:
            return "utf-8"
        return "latin-1"


def clean_cell(value: Any) -> str:
    """Normalise a captured value: ``None`` → ``""`` and no raw line breaks."""
    if value is None:
        return ""
    return _LINE_BREAKS.sub(" ", value).strip() if "\n" in value or "\r" in value else value


class _LineLocator:
    """
    Converts offsets inside a block into (line, column).  Offsets from one
    ``finditer`` are increasing, so counting is incremental → O(len(block))
    per pattern instead of O(len(block)) per match.
    """

    __slots__ = ("_text", "_first_line", "_pos", "_line", "_line_start")

    def __init__(self, text: str, first_line: int):
        self._text = text
        self._first_line = first_line
        self.reset()

    def reset(self) -> None:
        self._pos = 0
        self._line = self._first_line
        self._line_start = 0

    def locate(self, offset: int) -> tuple[int, int]:
        if offset < self._pos:
            self.reset()
        newlines = self._text.count("\n", self._pos, offset)
        if newlines:
            self._line += newlines
            self._line_start = self._text.rfind("\n", self._pos, offset) + 1
        self._pos = offset
        return self._line, offset - self._line_start + 1


def _separator_values(text: str, prepared: PreparedSearch) -> dict[str, str]:
    """Named groups of the event separator, matched at the start of the block."""
    if prepared.separator is None or not prepared.separator_columns:
        return {}
    match = prepared.separator.match(text)
    if match is None:
        return {}
    groups = match.groupdict()
    return {column: clean_cell(groups.get(group)) for group, column in prepared.separator_columns}


def _search_block_matches(
    text: str,
    start_line: int,
    prepared: PreparedSearch,
    label: str,
    rows: list[RowDict],
    limit: int,
    default_date: str,
) -> bool:
    """Row mode ``match``: one row per match. Returns True if ``limit`` hit."""
    context = _separator_values(text, prepared)
    locator = _LineLocator(text, start_line)
    for cp in prepared.patterns:
        locator.reset()
        for match in cp.regex.finditer(text):
            line, column = locator.locate(match.start())
            row: RowDict = {"File": label, "Line": line, "Column": column, "Pattern": cp.name}
            row.update(context)
            if cp.group_columns:
                groups = match.groupdict()
                for group, column_name in cp.group_columns:
                    value = clean_cell(groups.get(group))
                    # The match's own value wins; the separator value is the fallback.
                    if value or column_name not in row:
                        row[column_name] = value
            else:
                row[cp.match_column] = clean_cell(match.group(0))
            if prepared.normalize_timestamps:
                add_normalized_timestamp(row, default_date)
            rows.append(row)
            if limit and len(rows) >= limit:
                return True
    return False


def _search_block_merged(
    text: str,
    start_line: int,
    prepared: PreparedSearch,
    label: str,
    rows: list[RowDict],
    limit: int,
    default_date: str,
) -> bool:
    """
    Row mode ``block``: one merged row per block (ported from Glint's
    ``extract_matches_from_event_block``). Each pattern is searched once;
    for every column the first non-empty value wins — separator groups
    first, then patterns in list order — so later patterns never overwrite.
    """
    values: dict[str, str] = {k: v for k, v in _separator_values(text, prepared).items() if v}
    matched: list[str] = []
    found_data = False
    for cp in prepared.patterns:
        match = cp.regex.search(text)
        if match is None:
            continue
        matched.append(cp.name)
        if cp.group_columns:
            groups = match.groupdict()
            candidates = [(column, clean_cell(groups.get(group))) for group, column in cp.group_columns]
        else:
            candidates = [(cp.match_column, clean_cell(match.group(0)))]
        for column, value in candidates:
            if value:
                found_data = True
                values.setdefault(column, value)
    if not found_data:
        return False   # separator values alone do not make a row

    row: RowDict = {"File": label, "Line": start_line, "Pattern": ", ".join(matched)}
    row.update(values)
    if prepared.normalize_timestamps:
        add_normalized_timestamp(row, default_date)
    rows.append(row)
    return bool(limit and len(rows) >= limit)


def search_file(
    path: Path,
    prepared: PreparedSearch,
    options: SearchOptions,
    *,
    label: str,
    limit: int = 0,
    should_stop: Callable[[], bool] | None = None,
) -> FileResult:
    """Search a single file. Never raises for I/O problems — see ``FileResult.error``."""
    result = FileResult(label)
    search_block = _search_block_merged if prepared.row_mode == ROW_MODE_BLOCK else _search_block_matches
    try:
        size = path.stat().st_size
        if size == 0:
            return result

        with path.open("rb") as raw:
            sample = raw.read(SNIFF_SIZE)
        encoding = detect_encoding(sample, truncated=size > len(sample))
        if encoding is None:
            result.note = "skipped (binary file)"
            return result

        default_date = fallback_date(path) if prepared.normalize_timestamps else ""
        keyword = prepared.keyword

        with path.open("r", encoding=encoding, errors="replace") as handle:
            if options.whole_file and size <= WHOLE_FILE_MAX_BYTES:
                blocks: Iterable[tuple[int, str]] = [(1, handle.read())]
            else:
                if options.whole_file:
                    result.note = (
                        f"larger than {WHOLE_FILE_MAX_BYTES // (1024 * 1024)} MB, "
                        "searched in segments instead of as a whole"
                    )
                blocks = iter_blocks(handle, options.segmentation_mode, prepared.separator)

            for start_line, block in blocks:
                if should_stop is not None and should_stop():
                    break
                if keyword is not None and not keyword.search(block):
                    continue
                if search_block(block, start_line, prepared, label, result.rows, limit, default_date):
                    break
    except (OSError, UnicodeError, MemoryError) as exc:
        result.error = f"{type(exc).__name__}: {exc}"
    return result


def _search_file_task(path: str, label: str, options: SearchOptions, limit: int) -> FileResult:
    """Entry point executed inside a worker process (must stay module level)."""
    return search_file(Path(path), _prepare_cached(options), options, label=label, limit=limit)


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

def _terminate_pool(executor: ProcessPoolExecutor) -> None:
    """Kill worker processes (e.g. stuck in catastrophic regex backtracking)."""
    processes = getattr(executor, "_processes", None) or {}
    for process in list(processes.values()):
        try:
            process.terminate()
        except Exception:
            pass


def run_search(
    options: SearchOptions,
    *,
    on_schema: Callable[[list[str]], None],
    on_rows: Callable[[list[RowDict]], None],
    on_progress: Callable[[int, int], None],
    on_log: Callable[[str], None],
    should_stop: Callable[[], bool],
    workers: int = 1,
    use_processes: bool = True,
) -> SearchSummary:
    """
    Run a complete search. Results are delivered through ``on_rows`` in file
    order (also in parallel mode) so output is deterministic.
    Raises :class:`PatternError` / ``ValueError`` for invalid input.
    """
    started = time.perf_counter()
    summary = SearchSummary()

    prepared = prepare_search(options)
    if not prepared.patterns:
        raise ValueError("No regex patterns to search with.")
    on_schema(build_schema(prepared))

    on_log("Collecting files...")
    files = collect_files(options.folder, options.file_patterns)
    summary.total_files = len(files)
    if not files:
        on_log("No files found matching the file pattern(s).")
        summary.elapsed = time.perf_counter() - started
        return summary
    on_log(f"Found {len(files)} file(s). Searching with {len(prepared.patterns)} pattern(s)...")

    max_rows = max(0, options.max_rows)

    def accept(result: FileResult) -> bool:
        """Deliver one file's result. Returns False once the row limit is hit."""
        summary.searched_files += 1
        if result.error:
            summary.failed_files += 1
            on_log(f"[ERROR] {result.file_label}: {result.error}")
        elif result.note:
            on_log(f"[INFO] {result.file_label}: {result.note}")

        rows = result.rows
        if max_rows:
            remaining = max_rows - summary.total_rows
            if len(rows) >= remaining:
                rows = rows[:remaining]
                summary.limit_reached = True
        if rows:
            summary.total_rows += len(rows)
            on_rows(rows)
        on_progress(summary.searched_files, summary.total_files)
        return not summary.limit_reached

    def remaining_limit() -> int:
        return max_rows - summary.total_rows if max_rows else 0

    if use_processes:
        try:
            _run_in_processes(files, options, workers, accept, remaining_limit, should_stop, summary, on_log)
        except BrokenProcessPool as exc:
            # Only raised when worker processes cannot run at all (every file
            # crashes, none ever succeeds). A single crashing file is isolated
            # and skipped inside _run_in_processes instead.
            if summary.cancelled:
                pass
            else:
                on_log(f"[WARN] Worker processes unavailable ({exc}); continuing in-process.")
                done = summary.searched_files
                _run_in_thread(files[done:], options, prepared, accept, remaining_limit, should_stop, summary)
    else:
        _run_in_thread(files, options, prepared, accept, remaining_limit, should_stop, summary)

    if summary.limit_reached:
        on_log(f"Row limit ({max_rows}) reached — search stopped early.")
    summary.elapsed = time.perf_counter() - started
    return summary


def _run_in_thread(files, options, prepared, accept, remaining_limit, should_stop, summary) -> None:
    for path in files:
        if should_stop():
            summary.cancelled = True
            return
        result = search_file(
            path,
            prepared,
            options,
            label=file_label(path, options.folder),
            limit=remaining_limit(),
            should_stop=should_stop,
        )
        if should_stop():
            summary.cancelled = True
        if not accept(result) or summary.cancelled:
            return


WORKER_CRASH_ERROR = (
    "worker process crashed while searching this file "
    "(out of memory or a native crash?); file skipped"
)
# Crashes seen before any file succeeded may mean worker processes cannot run
# at all (e.g. a broken frozen build) rather than bad files. After this many
# such crashes, BrokenProcessPool is raised and run_search falls back in-process.
_MAX_CRASHES_WITHOUT_SUCCESS = 3


def _run_in_processes(files, options, workers, accept, remaining_limit, should_stop, summary, on_log) -> None:
    """
    Search ``files`` in a process pool, emitting results in file order.

    Crash handling: when a worker process dies (e.g. out of memory on a huge
    file), every task in flight fails with ``BrokenProcessPool`` and the
    culprit is unknown. The pool is restarted and those suspects are re-run
    one at a time; a file that crashes on its own is reported as failed and
    skipped. The crashing file is never searched in the GUI process.
    """
    workers = max(1, min(workers, len(files)))
    window = workers * 2                       # bounded queue → early stop is cheap
    context = multiprocessing.get_context("spawn")   # fork + Qt threads is unsafe

    def new_pool() -> ProcessPoolExecutor:
        return ProcessPoolExecutor(max_workers=workers, mp_context=context)

    executor = new_pool()
    pending: dict[Future, int] = {}
    finished: dict[int, FileResult] = {}
    isolate: deque[int] = deque()              # crash suspects, re-run one at a time
    unconfirmed: dict[int, FileResult] = {}    # crashes seen before any file succeeded
    any_success = False
    next_submit = 0
    next_emit = 0
    stop_now = False

    def submit(index: int) -> None:
        path = files[index]
        future = executor.submit(
            _search_file_task,
            str(path),
            file_label(path, options.folder),
            options,
            remaining_limit(),
        )
        pending[future] = index

    def submit_more() -> None:
        nonlocal next_submit
        try:
            if isolate:
                # Nothing else may run next to a suspect, or a crash is ambiguous again.
                if not pending:
                    submit(isolate[0])
                    isolate.popleft()
                return
            while next_submit < len(files) and len(pending) < window:
                submit(next_submit)
                next_submit += 1
        except BrokenProcessPool:
            # A worker died after the last wait(). The futures in flight will
            # report it; with nothing in flight, restart the pool right away.
            if not pending:
                handle_crash([])

    def handle_crash(crashed: list[int]) -> None:
        nonlocal executor
        suspects = sorted(set(crashed) | set(pending.values()))
        pending.clear()
        executor.shutdown(wait=False, cancel_futures=True)
        if len(suspects) == 1:
            index = suspects[0]
            result = FileResult(file_label(files[index], options.folder), error=WORKER_CRASH_ERROR)
            if any_success:
                finished[index] = result
            else:
                unconfirmed[index] = result
                if len(unconfirmed) >= _MAX_CRASHES_WITHOUT_SUCCESS:
                    raise BrokenProcessPool(
                        f"{len(unconfirmed)} files crashed their worker process and none succeeded")
        elif suspects:
            on_log(f"[WARN] A worker process crashed; re-running {len(suspects)} file(s) "
                   "one at a time to find the cause.")
            isolate.extend(suspects)
        executor = new_pool()

    def emit_ready() -> None:
        """Emit strictly in file order."""
        nonlocal next_emit, stop_now
        while next_emit in finished:
            if not accept(finished.pop(next_emit)):
                stop_now = True
                return
            next_emit += 1

    def has_work() -> bool:
        return bool(pending or isolate or next_submit < len(files))

    try:
        submit_more()
        while has_work() and not stop_now:
            done, _ = wait(pending, timeout=0.1, return_when=FIRST_COMPLETED)
            if should_stop():
                summary.cancelled = True
                break
            crashed: list[int] = []
            for future in done:
                index = pending.pop(future)
                try:
                    finished[index] = future.result()
                except BrokenProcessPool:
                    crashed.append(index)
                    continue
                except Exception as exc:          # unexpected error in worker
                    finished[index] = FileResult(
                        file_label(files[index], options.folder), error=f"{type(exc).__name__}: {exc}"
                    )
                if not any_success:
                    # Processes work, so earlier crashes really were caused by those files.
                    any_success = True
                    finished.update(unconfirmed)
                    unconfirmed.clear()
            if crashed:
                handle_crash(crashed)
            emit_ready()
            if not stop_now:
                submit_more()

        if not summary.cancelled and not stop_now and unconfirmed:
            # Every file crashed and there were too few to tell a broken setup
            # from bad files. Report them rather than risk crashing the GUI process.
            finished.update(unconfirmed)
            unconfirmed.clear()
            emit_ready()
    finally:
        aborted = summary.cancelled or stop_now
        if aborted:
            _terminate_pool(executor)
        executor.shutdown(wait=not aborted, cancel_futures=True)
