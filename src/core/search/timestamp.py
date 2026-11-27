"""
Timestamp normalisation (ported from Glint's ``build_timestamp``).

Turns the many time formats found in logs into one sortable
``YYYY-MM-DD HH:MM:SS`` string. A bare time such as ``12:00:00`` (Lobster logs
only write the time) gets its date from the file name (``2026_03_30.log``)
or, failing that, from the file's modification date — so rows from different
files can be sorted together.

Pure Python, no Qt: runs inside the search worker processes.
"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

# Named groups searched (in this order) for the value to normalise.
SOURCE_GROUPS: tuple[str, ...] = ("time", "timestamp", "datetime", "date")
NORMALIZED_COLUMN = "DateTime"

# English and German month names (servers with a German locale write "30/März/2026").
_MONTH_NAMES: dict[str, int] = {
    **{m: i for i, m in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1)},
    "mär": 3, "märz": 3, "mrz": 3, "mai": 5, "okt": 10, "dez": 12,
}
_MON = r"(?P<mon>(?i:" + "|".join(sorted(_MONTH_NAMES, key=len, reverse=True)) + r"))\.?"
_TIME = r"(?P<time>\d{1,2}:\d{2}(?::\d{2})?)"

# Each pattern is tried with re.search, first hit wins.
_FORMATS: tuple[re.Pattern, ...] = (
    # 2026-01-19T07:33:23,289 / 2026-01-19 07:33:23 / 2026/01/19 07:33
    re.compile(r"(?P<y>\d{4})[-/._](?P<m>\d{2})[-/._](?P<d>\d{2})[T ]+" + _TIME),
    # 19-Jan-2026 06:48:33.088 (Tomcat) / 19/Jan/2026:06:48:33 (Apache, NCSA)
    re.compile(r"(?P<d>\d{1,2})[-/ ]" + _MON + r"[-/ ](?P<y>\d{4})[: ]+" + _TIME),
    # 19.01.2026 06:48:33 (German)
    re.compile(r"(?P<d>\d{2})\.(?P<m>\d{2})\.(?P<y>\d{4})[ ,]+" + _TIME),
    # Jan 19 06:48:33 (syslog, no year)
    re.compile(_MON + r" {1,2}(?P<d>\d{1,2}) " + _TIME),
    # date only
    re.compile(r"(?P<y>\d{4})[-/._](?P<m>\d{2})[-/._](?P<d>\d{2})"),
    # bare time
    re.compile(r"^" + _TIME),
)

_FILENAME_DATE = re.compile(r"(?<!\d)(\d{4})[-_.](\d{2})[-_.](\d{2})(?!\d)")


def date_from_filename(path: Path | str) -> str:
    """``2026_03_30.request.log`` → ``2026-03-30`` (``""`` if there is no date)."""
    match = _FILENAME_DATE.search(Path(path).name)
    return "-".join(match.groups()) if match else ""


def fallback_date(path: Path) -> str:
    """Date used for bare times: from the file name, else the modification date."""
    found = date_from_filename(path)
    if found:
        return found
    try:
        return datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d")
    except (OSError, ValueError, OverflowError):
        return ""


def _hms(value: str) -> str:
    parts = value.split(":")
    if len(parts) == 2:
        parts.append("00")
    return ":".join(p.zfill(2) for p in parts[:3])


def normalize_timestamp(value: str, default_date: str = "") -> str:
    """
    Return ``YYYY-MM-DD HH:MM:SS`` (or ``YYYY-MM-DD`` for a bare date).
    Missing parts (year, whole date) come from ``default_date``. Values that
    cannot be parsed are returned unchanged, so nothing is ever lost.
    """
    text = (value or "").strip()
    if not text:
        return ""
    default_y, default_m, default_d = (default_date.split("-") + ["", "", ""])[:3]

    for pattern in _FORMATS:
        match = pattern.search(text)
        if not match:
            continue
        parts = match.groupdict()
        year = parts.get("y") or default_y
        month = f"{_MONTH_NAMES[parts['mon'].lower()]:02d}" if parts.get("mon") else (parts.get("m") or default_m)
        day = (parts.get("d") or default_d).zfill(2)
        date = f"{year}-{month}-{day}" if year and month and day.strip("0") else ""
        time = parts.get("time")
        if time:
            return f"{date} {_hms(time)}".strip()
        return date or text
    return text


def add_normalized_timestamp(row: dict, default_date: str) -> None:
    """Fill ``row[NORMALIZED_COLUMN]`` from the first non-empty source group."""
    for name in SOURCE_GROUPS:
        value = row.get(name)
        if value:
            row[NORMALIZED_COLUMN] = normalize_timestamp(str(value), default_date)
            return
    row[NORMALIZED_COLUMN] = ""
