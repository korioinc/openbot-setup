from __future__ import annotations

import os
import sys
from pathlib import Path

from .constants import (
    LINUX_DEFAULT_SERVICE_USER,
    LINUX_HOSTED_SERVICE_USER_PATH,
    LINUX_SERVICE_USER_PATTERN,
)
from .filesystem import is_regular_file

try:
    import pwd
except ImportError:
    pwd = None


def current_repository_root() -> Path:
    return Path.cwd().resolve()


def linux_service_user(
    service_user_file: Path = Path(LINUX_HOSTED_SERVICE_USER_PATH),
) -> str:
    if is_regular_file(service_user_file):
        try:
            candidate = service_user_file.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            candidate = ""
        if (
            candidate
            and candidate != "root"
            and LINUX_SERVICE_USER_PATTERN.fullmatch(candidate) is not None
        ):
            return candidate
    return LINUX_DEFAULT_SERVICE_USER


def linux_service_user_home(
    service_user_file: Path = Path(LINUX_HOSTED_SERVICE_USER_PATH),
) -> Path:
    username = linux_service_user(service_user_file)
    if pwd is not None:
        try:
            pw_dir = pwd.getpwnam(username).pw_dir
            if pw_dir:
                home = Path(pw_dir)
                if home.is_absolute():
                    return home
        except KeyError:
            pass
    return Path("/var/lib") / username


def infer_openbot_owner_home(openbot_data_dir: Path) -> Path | None:
    resolved = openbot_data_dir.expanduser().resolve()
    if resolved.name == "OpenBot" and resolved.parent.name == ".config":
        return resolved.parent.parent
    if (
        resolved.name == "OpenBot"
        and resolved.parent.name == "Application Support"
        and resolved.parent.parent.name == "Library"
    ):
        return resolved.parent.parent.parent
    return None


def default_agents_root(openbot_data_dir: Path | None = None) -> Path:
    if openbot_data_dir is not None:
        owner_home = infer_openbot_owner_home(openbot_data_dir)
        if owner_home is not None:
            return owner_home / "OpenBot" / "Agents"
        if pwd is not None and hasattr(os, "geteuid"):
            resolved = openbot_data_dir.expanduser().resolve()
            try:
                st = resolved.lstat()
            except OSError:
                st = None
            if st is not None and st.st_uid != os.geteuid():
                try:
                    pw_dir = pwd.getpwuid(st.st_uid).pw_dir
                except KeyError:
                    pw_dir = ""
                if pw_dir and Path(pw_dir).is_absolute():
                    return Path(pw_dir) / "OpenBot" / "Agents"
    return Path.home() / "OpenBot" / "Agents"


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
    return linux_service_user_home() / ".config" / "OpenBot"


def linux_openbot_service_command(action: str) -> str:
    return f"sudo openbot {action} && sudo systemctl {action} openbot"
