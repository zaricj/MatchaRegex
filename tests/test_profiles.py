"""Profile JSON format: round trip, validation and the legacy formats of both old apps."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app_paths import DEFAULT_PROFILES_FILE
from core.patterns.profiles import (
    PatternRule,
    Profile,
    ProfileLibrary,
    library_from_json,
    load_library,
    save_library,
)

UNIFIED = {
    "errors": {
        "mode": "block",
        "base": {"segmentation": "Custom", "separator": r"^(?P<time>\d{2}:\d{2}:\d{2})", "note": "kept"},
        "patterns": {
            "sql": r"statement:\s*(?P<sql>.+)",
            "socket": {"regex": "Connection reset", "header": "Error"},
        },
        "description": "kept too",
    },
}


def test_unified_round_trip_keeps_unknown_keys() -> None:
    library = library_from_json(UNIFIED)
    profile = library.profiles[0]
    assert (profile.mode, profile.segmentation) == ("block", "Custom")
    assert profile.rules[1] == PatternRule("socket", "Connection reset", "Error")
    assert library.to_json() == UNIFIED


def test_glint_format_becomes_block_mode_with_dotall() -> None:
    glint = {"ftp": {"base": {"separator": r"^\d{2}:"}, "patterns": {"default": r"Job:(?P<job>\d+).*?file=(?P<f>\S+)"}}}
    profile = library_from_json(glint).profiles[0]
    assert (profile.mode, profile.segmentation) == ("block", "Custom")
    assert profile.rules[0].regex.startswith("(?s)Job:")


def test_matcha_profile_format() -> None:
    data = {
        "default_profile": "errors",
        "base_patterns": {"header_pattern": "Error-log for '(?P<profile>[^']+)'"},
        "profiles": {"errors": {"caused_by_pattern": r"^\s*Caused by:\s*(?P<cause>.*)", "ignored": "x"}},
    }
    profile = library_from_json(data).profiles[0]
    assert profile.name == "errors" and profile.mode == "match"
    assert [r.name for r in profile.rules] == ["header_pattern", "caused_by_pattern"]


def test_matcha_config_presets() -> None:
    data = {"custom_regex_autofill": {"Mixed": {"regex_expression": [
        r"(?P<ip>\d+\.\d+\.\d+\.\d+)",
        {"name": "Pattern3", "expression": "timeout", "header": "Problem"},
        r"Pattern7 = user=(?P<user>\w+)",
    ]}}}
    rules = library_from_json(data).profiles[0].rules
    assert [(r.name, r.regex, r.header) for r in rules] == [
        ("pattern_1", r"(?P<ip>\d+\.\d+\.\d+\.\d+)", ""),
        ("Pattern3", "timeout", "Problem"),
        ("Pattern7", r"user=(?P<user>\w+)", ""),
    ]


def test_validation_reports_problems() -> None:
    library = ProfileLibrary([
        Profile("a", segmentation="Custom", separator="", rules=[PatternRule("x", "(")]),
        Profile("a", mode="weird", rules=[]),
    ])
    messages = [issue.message for issue in library.validate()]
    assert "Custom segmentation needs an event separator." in messages
    assert any(m.startswith("Invalid regex") for m in messages)
    assert "Duplicate profile name 'a'." in messages
    assert "Unknown row mode 'weird'." in messages
    assert "Add at least one pattern." in messages


def test_save_is_atomic_and_keeps_backup(tmp_path: Path) -> None:
    path = tmp_path / "profiles.json"
    library = library_from_json(UNIFIED)
    save_library(path, library)
    library.profiles[0].name = "renamed"
    save_library(path, library)
    assert json.loads(path.read_text(encoding="utf-8")).keys() == {"renamed"}
    assert json.loads((tmp_path / "profiles.json.bak").read_text(encoding="utf-8")).keys() == {"errors"}
    with pytest.raises(ValueError):
        save_library(path, ProfileLibrary([Profile("bad", rules=[PatternRule("x", "(")])]))


def test_preview_columns() -> None:
    profile = library_from_json(UNIFIED).profiles[0]
    assert profile.preview_columns() == ["time", "sql", "Error"]


def test_bundled_default_library_is_valid() -> None:
    library = load_library(DEFAULT_PROFILES_FILE)
    assert library.validate() == []
    assert {"lobster_log", "http_requests_general", "https_request_logs"} <= set(library.names())
