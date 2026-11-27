r"""
Pattern profiles: the one JSON format used by the app, its editor and imports.

On disk a *profile library* maps a profile name to::

    {
      "mode": "block",                       # row mode: "match" or "block"
      "base": {
        "segmentation": "Custom",            # Auto | Timestamp | Exception | Line | Custom
        "separator": "^(?P<time>\\d{2}:\\d{2}:\\d{2})"   # used by "Custom"
      },
      "patterns": {
        "sql_exception": "exception on sql statement:\\s*(?P<sql>.+)",
        "socket_error": {"regex": "Connection reset by peer", "header": "Error"}
      }
    }

A pattern is either a plain regex string or ``{"regex", "header"}``; the
header names the column for patterns *without* named groups (default
``Match``). Pattern order matters in block mode: the first non-empty value of
each column wins.

:func:`library_from_json` also reads the formats of the two apps that were
merged into this one, so old files can still be imported:

* Glint ``patterns.json`` (``base.separator`` + ``patterns``, no ``mode``) →
  block mode, Custom segmentation. Glint compiled every pattern with
  ``DOTALL``; that is kept by prefixing ``(?s)``.
* MatchaRegex profile JSON (``base_patterns`` / ``profiles``; every string
  whose key contains ``pattern`` is a regex).
* MatchaRegex ``config.json`` presets (``custom_regex_autofill``).

Pure Python, no Qt.
"""
from __future__ import annotations

import copy
import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from core.search.engine import (
    BASE_COLUMNS,
    BLOCK_BASE_COLUMNS,
    ROW_MODE_BLOCK,
    ROW_MODE_MATCH,
    ROW_MODES,
    PatternDef,
    SearchOptions,
    build_schema,
    prepare_search,
)
from core.search.segmenters import CUSTOM_MODE, SEGMENTATION_MODES

SEPARATOR_KEY = "separator"
SEGMENTATION_KEY = "segmentation"
DEFAULT_SEPARATOR = r"^(?P<time>\d{2}:\d{2}:\d{2})"
LEGACY_PRESETS_KEY = "custom_regex_autofill"

# Engine compile flags for patterns (separators are compiled without flags).
PATTERN_FLAGS = re.MULTILINE


class IssueField(Enum):
    PROFILE = "profile"
    NAME = "name"
    SEPARATOR = "separator"
    REGEX = "regex"
    HEADER = "header"


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    """One problem that blocks saving. ``rule`` is ``None`` for profile-level problems."""
    profile: int
    rule: int | None
    field: IssueField
    message: str


@dataclass(slots=True)
class PatternRule:
    name: str
    regex: str
    header: str = ""

    def to_json(self) -> str | dict[str, str]:
        return {"regex": self.regex, "header": self.header} if self.header.strip() else self.regex

    def to_def(self) -> PatternDef:
        return PatternDef(self.name, self.regex, self.header)


@dataclass(slots=True)
class Profile:
    name: str
    mode: str = ROW_MODE_MATCH
    segmentation: str = "Auto"
    separator: str = ""
    rules: list[PatternRule] = field(default_factory=list)
    # Unknown keys are carried through untouched so saving never loses data.
    extra_base: dict[str, Any] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict)

    # ----- JSON -----

    @classmethod
    def from_json(cls, name: str, data: Any) -> Profile:
        if not isinstance(data, dict):
            raise TypeError(f"Profile '{name}' must be a JSON object")
        base = data.get("base", {})
        patterns = data.get("patterns", {})
        if not isinstance(base, dict):
            raise TypeError(f"'base' in profile '{name}' must be a JSON object")
        if not isinstance(patterns, dict):
            raise TypeError(f"'patterns' in profile '{name}' must be a JSON object")

        separator = base.get(SEPARATOR_KEY, "")
        if not isinstance(separator, str):
            raise TypeError(f"'separator' in profile '{name}' must be a string")
        legacy_glint = "mode" not in data
        mode = str(data.get("mode", ROW_MODE_BLOCK if legacy_glint else ROW_MODE_MATCH))
        segmentation = str(base.get(SEGMENTATION_KEY) or (CUSTOM_MODE if separator.strip() else "Auto"))

        rules: list[PatternRule] = []
        for rule_name, value in patterns.items():
            if isinstance(value, str):
                regex, header = value, ""
            elif isinstance(value, dict) and isinstance(value.get("regex", ""), str):
                regex, header = value.get("regex", ""), str(value.get("header", "") or "")
            else:
                raise TypeError(f"Pattern '{rule_name}' in profile '{name}' must be a string "
                                "or an object with 'regex'")
            if legacy_glint:
                regex = with_dotall(regex)
            rules.append(PatternRule(str(rule_name), regex, header))

        return cls(
            name=name,
            mode=mode,
            segmentation=segmentation,
            separator=separator,
            rules=rules,
            extra_base={k: copy.deepcopy(v) for k, v in base.items() if k not in (SEPARATOR_KEY, SEGMENTATION_KEY)},
            extra={k: copy.deepcopy(v) for k, v in data.items() if k not in ("mode", "base", "patterns")},
        )

    def to_json(self) -> dict[str, Any]:
        base: dict[str, Any] = {SEGMENTATION_KEY: self.segmentation, SEPARATOR_KEY: self.separator}
        base.update(copy.deepcopy(self.extra_base))
        data: dict[str, Any] = {
            "mode": self.mode,
            "base": base,
            "patterns": {rule.name: rule.to_json() for rule in self.rules},
        }
        data.update(copy.deepcopy(self.extra))
        return data

    # ----- helpers -----

    def pattern_defs(self) -> tuple[PatternDef, ...]:
        return tuple(rule.to_def() for rule in self.rules)

    def unique_rule_name(self, stem: str = "new_pattern") -> str:
        return unique_name(stem, {rule.name for rule in self.rules})

    def preview_columns(self) -> list[str]:
        """Columns a search with this profile would produce (from every regex that compiles)."""
        defs = tuple(r.to_def() for r in self.rules if r.regex and regex_error(r.regex, PATTERN_FLAGS) is None)
        separator_ok = self.separator.strip() and regex_error(self.separator) is None
        segmentation = self.segmentation if (self.segmentation != CUSTOM_MODE or separator_ok) else "Auto"
        mode = self.mode if self.mode in ROW_MODES else ROW_MODE_MATCH
        try:
            prepared = prepare_search(SearchOptions(
                folder=Path("."), patterns=defs, segmentation_mode=segmentation,
                separator=self.separator if separator_ok else "", row_mode=mode))
        except ValueError:
            return []
        base = set(BLOCK_BASE_COLUMNS if mode == ROW_MODE_BLOCK else BASE_COLUMNS)
        return [c for c in build_schema(prepared) if c not in base]


@dataclass(slots=True)
class ProfileLibrary:
    profiles: list[Profile] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        """Serialise to the on-disk shape (call only when ``validate()`` is empty)."""
        return {profile.name: profile.to_json() for profile in self.profiles}

    def clone(self) -> ProfileLibrary:
        return copy.deepcopy(self)

    def names(self) -> list[str]:
        return [p.name for p in self.profiles]

    def get(self, name: str) -> Profile | None:
        return next((p for p in self.profiles if p.name == name), None)

    def unique_profile_name(self, stem: str = "new_profile") -> str:
        return unique_name(stem, set(self.names()))

    def put(self, profile: Profile) -> None:
        """Replace the profile with the same name, or append it."""
        for i, existing in enumerate(self.profiles):
            if existing.name == profile.name:
                self.profiles[i] = profile
                return
        self.profiles.append(profile)

    def validate(self) -> list[ValidationIssue]:
        """Every problem that would make the library unusable or ambiguous."""
        issues: list[ValidationIssue] = []
        seen_profiles: set[str] = set()
        for pi, profile in enumerate(self.profiles):
            name = profile.name.strip()
            if not name:
                issues.append(ValidationIssue(pi, None, IssueField.NAME, "Profile name must not be empty."))
            elif name != profile.name:
                issues.append(ValidationIssue(pi, None, IssueField.NAME, "Profile name has leading/trailing spaces."))
            elif name in seen_profiles:
                issues.append(ValidationIssue(pi, None, IssueField.NAME, f"Duplicate profile name '{name}'."))
            seen_profiles.add(name)

            if profile.mode not in ROW_MODES:
                issues.append(ValidationIssue(pi, None, IssueField.PROFILE, f"Unknown row mode '{profile.mode}'."))
            if profile.segmentation not in SEGMENTATION_MODES:
                issues.append(ValidationIssue(
                    pi, None, IssueField.PROFILE, f"Unknown segmentation '{profile.segmentation}'."))
            if profile.segmentation == CUSTOM_MODE and not profile.separator:
                issues.append(ValidationIssue(
                    pi, None, IssueField.SEPARATOR, "Custom segmentation needs an event separator."))
            elif profile.separator and (error := regex_error(profile.separator)):
                issues.append(ValidationIssue(pi, None, IssueField.SEPARATOR, f"Separator: {error}"))

            if not profile.rules:
                issues.append(ValidationIssue(pi, None, IssueField.PROFILE, "Add at least one pattern."))

            seen_rules: set[str] = set()
            for ri, rule in enumerate(profile.rules):
                rule_name = rule.name.strip()
                if not rule_name:
                    issues.append(ValidationIssue(pi, ri, IssueField.NAME, "Pattern name must not be empty."))
                elif rule_name != rule.name:
                    issues.append(ValidationIssue(pi, ri, IssueField.NAME, "Pattern name has leading/trailing spaces."))
                elif rule_name in seen_rules:
                    issues.append(ValidationIssue(pi, ri, IssueField.NAME, f"Duplicate pattern name '{rule_name}'."))
                seen_rules.add(rule_name)

                if not rule.regex:
                    issues.append(ValidationIssue(pi, ri, IssueField.REGEX, "Regex must not be empty."))
                elif error := regex_error(rule.regex, PATTERN_FLAGS):
                    issues.append(ValidationIssue(pi, ri, IssueField.REGEX, error))
        return issues


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def regex_error(pattern: str, flags: int = 0) -> str | None:
    """A readable compile error for ``pattern``, or ``None`` if it compiles."""
    try:
        re.compile(pattern, flags)
    except re.error as exc:
        position = f" at position {exc.pos}" if exc.pos is not None else ""
        return f"Invalid regex{position}: {exc.msg}"
    return None


def with_dotall(regex: str) -> str:
    """Make ``.`` match newlines, as Glint's ``re.DOTALL`` did."""
    if not regex or regex.startswith("(?s") or "." not in regex:
        return regex
    return "(?s)" + regex


def unique_name(stem: str, taken: set[str]) -> str:
    if stem not in taken:
        return stem
    index = 2
    while f"{stem}_{index}" in taken:
        index += 1
    return f"{stem}_{index}"


# ---------------------------------------------------------------------------
# Reading (incl. legacy formats) and writing
# ---------------------------------------------------------------------------

# Legacy MatchaRegex preset entries were sometimes "name = expression" strings.
_LEGACY_ENTRY = re.compile(r"^(?P<name>[A-Za-z_]\w*) = (?P<expression>.+)$", re.DOTALL)


def _rules_from_preset_entries(entries: Any) -> list[PatternRule]:
    rules: list[PatternRule] = []
    taken: set[str] = set()
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, dict):
            name = str(entry.get("name", "") or "").strip()
            regex = str(entry.get("expression", "") or "").strip()
            header = str(entry.get("header", "") or "").strip()
        else:
            name, regex, header = "", str(entry).strip(), ""
            legacy = _LEGACY_ENTRY.match(regex)
            if legacy and "pattern" in legacy["name"].lower() and regex_error(legacy["expression"]) is None:
                name, regex = legacy["name"], legacy["expression"]
        if not regex:
            continue
        name = unique_name(name or f"pattern_{len(rules) + 1}", taken)
        taken.add(name)
        rules.append(PatternRule(name, regex, header))
    return rules


def _matcha_profile_rules(payload: dict, parent: str = "") -> list[PatternRule]:
    """Every string whose key contains ``pattern``; the dotted path is the name."""
    rules: list[PatternRule] = []
    for key, value in payload.items():
        path = f"{parent}.{key}" if parent else str(key)
        if isinstance(value, dict):
            rules.extend(_matcha_profile_rules(value, path))
        elif isinstance(value, str) and value.strip() and "pattern" in str(key).lower():
            rules.append(PatternRule(path.replace(".", "_"), value.strip()))
    return rules


def _merge(base: Any, selected: Any) -> dict:
    merged = dict(base) if isinstance(base, dict) else {}
    for key, value in (selected.items() if isinstance(selected, dict) else []):
        if isinstance(merged.get(key), dict) and isinstance(value, dict):
            merged[key] = {**merged[key], **value}
        else:
            merged[key] = value
    return merged


def library_from_json(data: Any) -> ProfileLibrary:
    """Build a library from any supported JSON shape. Raises ``TypeError``/``ValueError``."""
    if not isinstance(data, dict):
        raise TypeError("A pattern profile file must contain a JSON object")

    if isinstance(data.get(LEGACY_PRESETS_KEY), dict):          # MatchaRegex config.json
        return ProfileLibrary([
            Profile(str(name), rules=_rules_from_preset_entries(
                value.get("regex_expression") if isinstance(value, dict) else None))
            for name, value in data[LEGACY_PRESETS_KEY].items()
        ])

    if isinstance(data.get("profiles"), dict) and ("base_patterns" in data or "default_profile" in data):
        profiles = data["profiles"] or {"default": {}}           # MatchaRegex profile JSON
        return ProfileLibrary([
            Profile(str(name), rules=_matcha_profile_rules(_merge(data.get("base_patterns"), value)))
            for name, value in profiles.items()
        ])

    return ProfileLibrary([Profile.from_json(str(name), value) for name, value in data.items()])


def load_library(path: Path) -> ProfileLibrary:
    with Path(path).open("r", encoding="utf-8-sig") as handle:
        return library_from_json(json.load(handle))


def save_library(path: Path, library: ProfileLibrary, backup: bool = True) -> None:
    """
    Validate and write atomically (temp file + ``os.replace``), so a crash never
    leaves a truncated file. With ``backup`` the previous file is kept as ``.bak``.
    """
    issues = library.validate()
    if issues:
        raise ValueError(f"{len(issues)} problem(s), first: {issues[0].message}")
    text = json.dumps(library.to_json(), indent=2, ensure_ascii=False) + "\n"

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if backup and path.is_file():
            shutil.copy2(path, path.with_name(path.name + ".bak"))
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def ensure_library(path: Path, default: Path) -> None:
    """Create the user's library from the bundled default on first start."""
    path = Path(path)
    if not path.exists() and Path(default).is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(default, path)
