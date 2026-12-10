from __future__ import annotations

import json
import os
import stat
import tempfile
from pathlib import Path
from typing import Any

from .errors import ExportError


def is_regular_directory(path: Path) -> bool:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return False
    return stat.S_ISDIR(mode) and not stat.S_ISLNK(mode)


def is_regular_file(path: Path) -> bool:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return False
    return stat.S_ISREG(mode) and not stat.S_ISLNK(mode)


def read_utf8_text(path: Path, label: str) -> str:
    if not is_regular_file(path):
        raise ExportError(f"{label}: expected regular file at {path}")
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ExportError(f"{label}: expected UTF-8 text at {path}") from exc


def read_json_file(path: Path, label: str) -> Any:
    text = read_utf8_text(path, label)
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ExportError(f"{label}: invalid JSON at {path}") from exc


def render_json_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def resolve_target_ownership(path: Path) -> tuple[int, int] | None:
    if not hasattr(os, "geteuid") or not hasattr(os, "lchown"):
        return None
    if os.geteuid() != 0:
        return None
    try:
        st = path.lstat()
    except OSError:
        return None
    if st.st_uid == 0 and st.st_gid == 0:
        return None
    return (st.st_uid, st.st_gid)


def apply_ownership(path: Path, owner: tuple[int, int] | None) -> None:
    if owner is None or not hasattr(os, "lchown"):
        return
    os.lchown(path, owner[0], owner[1])


def apply_ownership_tree(root: Path, owner: tuple[int, int] | None) -> None:
    if owner is None or not hasattr(os, "lchown"):
        return
    apply_ownership(root, owner)
    for entry in sorted(root.rglob("*")):
        apply_ownership(entry, owner)


def ensure_directory(
    path: Path,
    *,
    owner: tuple[int, int] | None = None,
    mode: int | None = None,
) -> None:
    missing: list[Path] = []
    current = path
    while not current.exists() and not current.is_symlink():
        missing.append(current)
        parent = current.parent
        if parent == current:
            break
        current = parent
    for directory in reversed(missing):
        directory.mkdir(exist_ok=True)
        apply_ownership(directory, owner)
        if mode is not None:
            os.chmod(directory, mode)


def write_bytes_atomic(
    path: Path,
    payload: bytes,
    mode: int | None = None,
    owner: tuple[int, int] | None = None,
) -> None:
    ensure_directory(path.parent, owner=owner)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
        apply_ownership(tmp_path, owner)
        if mode is not None:
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
