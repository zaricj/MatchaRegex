from __future__ import annotations

import pytest

from core.search.timestamp import date_from_filename, normalize_timestamp


@pytest.mark.parametrize(("value", "expected"), [
    ("06:48:33", "2026-03-30 06:48:33"),
    ("06:48:33.088", "2026-03-30 06:48:33"),
    ("2026-01-19T07:33:23,289", "2026-01-19 07:33:23"),
    ("2026-01-19 07:33:23", "2026-01-19 07:33:23"),
    ("19-Jan-2026 06:48:33.088", "2026-01-19 06:48:33"),
    ("15/Apr/2026:00:00:10", "2026-04-15 00:00:10"),
    ("19.01.2026 06:48:33", "2026-01-19 06:48:33"),
    ("May  1 12:00:00", "2026-05-01 12:00:00"),
    ("30/März/2026:00:00:08 +0000", "2026-03-30 00:00:08"),
    ("01-Okt-2026 10:00:00", "2026-10-01 10:00:00"),
    ("Dez 24 18:30:00", "2026-12-24 18:30:00"),
    ("2026-01-19", "2026-01-19"),
    ("not a time", "not a time"),
    ("", ""),
])
def test_normalize_timestamp(value: str, expected: str) -> None:
    assert normalize_timestamp(value, "2026-03-30") == expected


def test_bare_time_without_default_date() -> None:
    assert normalize_timestamp("12:00:00", "") == "12:00:00"


def test_date_from_filename() -> None:
    assert date_from_filename("2026_03_30.request.log") == "2026-03-30"
    assert date_from_filename("logs/2026-03-30_message.log") == "2026-03-30"
    assert date_from_filename("server.log") == ""
