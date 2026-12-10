from __future__ import annotations

import stat
from pathlib import Path

from .constants import AGENT_INSTRUCTIONS_FILENAME, AGENT_INSTRUCTION_FILENAMES
from .errors import ApplyError, OpenBotSetupError, PlanError
from .filesystem import ensure_directory, is_regular_directory, is_regular_file, write_bytes_atomic


def read_workspace_instructions(
    workspace_path: str | None,
    *,
    error_cls: type[OpenBotSetupError] = PlanError,
) -> str | None:
    if not workspace_path:
        return None
    workspace = Path(workspace_path)
    if workspace.is_symlink():
        raise error_cls(f"agent workspace path is a symlink: {workspace}")
    if not workspace.exists():
        return None
    if not is_regular_directory(workspace):
        raise error_cls(f"agent workspace path is not a regular directory: {workspace}")

    resolved_root = workspace.resolve()
    for filename in AGENT_INSTRUCTION_FILENAMES:
        candidate = workspace / filename
        if not candidate.exists() and not candidate.is_symlink():
            continue
        if candidate.is_symlink():
            try:
                target = candidate.resolve()
            except (OSError, RuntimeError) as exc:
                raise error_cls(f"invalid instruction symlink: {candidate}") from exc
            if not target.is_relative_to(resolved_root) or not is_regular_file(target):
                raise error_cls(f"invalid instruction symlink: {candidate}")
        else:
            if not is_regular_file(candidate):
                raise error_cls(f"instruction path is not a regular file: {candidate}")
            target = candidate
        try:
            text = target.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise error_cls(f"failed to read instruction file {target}: {exc}") from exc
        return text if text else None
    return None


def sync_agent_workspace_instructions(
    workspace_path: Path,
    desired_text: str | None,
    *,
    owner: tuple[int, int] | None = None,
) -> None:
    if workspace_path.exists() or workspace_path.is_symlink():
        if not is_regular_directory(workspace_path):
            raise ApplyError(f"agent workspace path is not a regular directory: {workspace_path}")
    else:
        if not desired_text:
            return
        ensure_directory(workspace_path, owner=owner)

    if desired_text:
        target = workspace_path / AGENT_INSTRUCTIONS_FILENAME
        if target.is_symlink():
            raise ApplyError(f"instruction path is a symlink: {target}")
        if target.exists() and not is_regular_file(target):
            raise ApplyError(f"instruction path is not a regular file: {target}")
        desired_bytes = desired_text.encode("utf-8")
        mode = 0o644
        if is_regular_file(target):
            if target.read_bytes() == desired_bytes:
                return
            mode = stat.S_IMODE(target.stat().st_mode)
        write_bytes_atomic(target, desired_bytes, mode=mode, owner=owner)
    else:
        for filename in AGENT_INSTRUCTION_FILENAMES:
            target = workspace_path / filename
            if target.is_symlink():
                raise ApplyError(f"instruction path is a symlink: {target}")
            if is_regular_file(target):
                target.unlink()
            elif target.exists():
                raise ApplyError(f"instruction path is not a regular file: {target}")
