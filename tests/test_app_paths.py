"""Location of the user's profile library."""
from __future__ import annotations

import sys
from pathlib import Path

import app_paths


def test_portable_config_wins_when_present(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "profiles.json").write_text("{}", encoding="utf-8")
    assert app_paths.resolve_config_dir(tmp_path) == tmp_path / "config"


def test_user_dir_without_portable_config(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir()  # an empty folder does not enable portable mode
    assert app_paths.resolve_config_dir(tmp_path) == app_paths.user_config_dir()


def test_user_config_dir_uses_platform_location(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    result = app_paths.user_config_dir()
    assert result.name == app_paths.APP_NAME
    if sys.platform == "win32":
        assert result.parent == tmp_path / "roaming"
    elif sys.platform != "darwin":
        assert result.parent == tmp_path / "xdg"
