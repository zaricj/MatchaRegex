"""Central place for filesystem locations (works from source and when frozen)."""
import os
import sys
from pathlib import Path

# From source this is ``src/``. In a Nuitka standalone build ``__file__`` points
# into the ``main.dist`` folder, where build.ps1 places the data files.
if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
    APP_DIR = Path(sys._MEIPASS)  # PyInstaller fallback
else:
    APP_DIR = Path(__file__).resolve().parent

APP_NAME = "MatchaRegex"



def user_config_dir() -> Path:
    """Per-user, writable folder for the app's data (independent of the install location)."""
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        base = str(Path.home() / "Library" / "Application Support")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / APP_NAME


def resolve_config_dir(app_dir: Path = APP_DIR) -> Path:
    """Where the profile library lives.

    Portable mode: if ``<app>/config/profiles.json`` exists (an existing source
    checkout, or a build made with ``build.ps1 -IncludeConfig``), keep using it.
    Otherwise use the per-user folder, so the app also works from a read-only
    install location and rebuilding the app never touches the user's profiles.
    """
    portable = app_dir / "config"
    if (portable / "profiles.json").is_file():
        return portable
    return user_config_dir()


# The user's profile library (created from the bundled default on first start).
CONFIG_DIR: Path = resolve_config_dir()
PROFILES_FILE: Path = CONFIG_DIR / "profiles.json"
DEFAULT_PROFILES_FILE: Path = APP_DIR / "patterns" / "default_profiles.json"

ASSETS_DIR: Path = APP_DIR / "gui" / "assets"
IMAGES_DIR: Path = ASSETS_DIR / "images"
STYLE_FILE: Path = ASSETS_DIR / "styles" / "app.qss"
APP_ICON_FILE: Path = IMAGES_DIR / "matcha-latte.png"


def image(name: str) -> str:
    """Path of a bundled image as a string (for QIcon / QPixmap)."""
    return str(IMAGES_DIR / name)
