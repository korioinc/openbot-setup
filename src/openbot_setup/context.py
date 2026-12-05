from __future__ import annotations

import os
import sys
from pathlib import Path


def current_repository_root() -> Path:
    return Path.cwd().resolve()


def default_openbot_data_dir() -> Path:
    override = os.environ.get("OPENBOT_DATA_DIR")
    if override and override.strip():
        return Path(override.strip()).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "OpenBot"
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
        return base / "OpenBot"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "OpenBot"
