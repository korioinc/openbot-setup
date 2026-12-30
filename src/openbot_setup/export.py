from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .bindings import (
    commit_staged_binding,
    discard_staged_binding,
    load_binding_cache,
    render_bindings_bytes,
    stage_binding_write,
)
from .constants import (
    AGENTS_DIRNAME,
    AGENT_INSTRUCTIONS_FILENAME,
    AGENT_METADATA_FILENAME,
    MANAGED_EXPORT_FILES,
    OPENBOT_DB_FILENAME,
    SKILLS_CACHE_DIRNAME,
    SKILLS_DIRNAME,
)
from .context import current_repository_root, default_openbot_data_dir
from .errors import ExportError
from .filesystem import (
    is_regular_directory,
    is_regular_file,
    render_json_bytes,
    write_bytes_atomic,
)
from .openbot_db import read_database_snapshot
from .openbot_files import read_files_snapshot
from .safe_storage import SafeStorageResolver
from .skill_ignore import SkillIgnoreMatcher
from .skills import (
    export_cached_skills,
    export_shared_skill_updates,
    index_shared_skills,
)
from .snapshot import ExportSnapshot, build_export_snapshot


@dataclass(frozen=True)
class ExportResult:
    output_dir: Path
    snapshot: ExportSnapshot
    changed: bool
    warnings: tuple[str, ...] = ()


def _preflight_output_dir(output_dir: Path) -> None:
    if output_dir.exists() or output_dir.is_symlink():
        if not is_regular_directory(output_dir):
            raise ExportError(f"output path is not a regular directory: {output_dir}")
    agents_root = output_dir / AGENTS_DIRNAME
    if agents_root.exists() or agents_root.is_symlink():
        if not is_regular_directory(agents_root):
            raise ExportError(f"agents path is not a regular directory: {agents_root}")
    skills_root = output_dir / SKILLS_DIRNAME
    if skills_root.exists() or skills_root.is_symlink():
        if not is_regular_directory(skills_root):
            raise ExportError(f"skills path is not a regular directory: {skills_root}")
    cache_root = skills_root / SKILLS_CACHE_DIRNAME
    if cache_root.exists() or cache_root.is_symlink():
        if not is_regular_directory(cache_root):
            raise ExportError(f"skills cache path is not a regular directory: {cache_root}")
    for filename in MANAGED_EXPORT_FILES:
        target = output_dir / filename
        if target.exists() or target.is_symlink():
            if not is_regular_file(target):
                raise ExportError(
                    f"managed export target is not a regular file: {target}"
                )


def _rendered_payloads(snapshot: ExportSnapshot) -> dict[str, bytes]:
    return {
        "channels.json": render_json_bytes(snapshot.channels),
        "mcp.json": render_json_bytes(snapshot.mcp),
        "server.json": render_json_bytes(snapshot.server),
        "settings.json": render_json_bytes(snapshot.settings),
        "vault.json": render_json_bytes(snapshot.vault),
        "workflows.json": render_json_bytes(snapshot.workflows),
    }


def _agents_tree_manifest(root: Path) -> list[tuple[str, str, bytes | None]]:
    manifest: list[tuple[str, str, bytes | None]] = []
    for path in sorted(root.rglob("*"), key=lambda p: p.relative_to(root).as_posix()):
        if path.name == ".DS_Store":
            continue
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            raise ExportError(f"agents tree contains symlink: {path}")
        if path.is_dir():
            manifest.append((rel, "dir", None))
        elif path.is_file():
            manifest.append((rel, "file", path.read_bytes()))
        else:
            raise ExportError(f"agents tree contains unsupported entry: {path}")
    return manifest


def _publish_agents_dir(
    output_dir: Path,
    agents: Sequence[dict[str, Any]],
    agent_instructions: dict[str, str],
) -> bool:
    agents_root = output_dir / AGENTS_DIRNAME
    if agents_root.exists() or agents_root.is_symlink():
        if not is_regular_directory(agents_root):
            raise ExportError(f"agents path is not a regular directory: {agents_root}")

    output_dir.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".openbot-agents-stage-", dir=output_dir))
    backup: Path | None = None
    moved_old = False
    committed = False
    try:
        for agent in sorted(agents, key=lambda a: str(a["key"])):
            slug = str(agent["key"])
            agent_dir = stage / slug
            agent_dir.mkdir(parents=True, exist_ok=True)
            metadata = {k: v for k, v in agent.items() if k != "key"}
            write_bytes_atomic(
                agent_dir / AGENT_METADATA_FILENAME,
                render_json_bytes(metadata),
            )
            instr_text = agent_instructions.get(slug)
            if instr_text:
                write_bytes_atomic(
                    agent_dir / AGENT_INSTRUCTIONS_FILENAME,
                    instr_text.encode("utf-8"),
                )

        if agents_root.exists() and _agents_tree_manifest(stage) == _agents_tree_manifest(agents_root):
            return False

        if agents_root.exists():
            backup = Path(tempfile.mkdtemp(prefix=".openbot-agents-backup-", dir=output_dir))
            os.replace(agents_root, backup / AGENTS_DIRNAME)
            moved_old = True
        os.replace(stage, agents_root)
        committed = True
        return True
    except Exception:
        if not committed and moved_old and backup is not None:
            saved = backup / AGENTS_DIRNAME
            if saved.exists() and not agents_root.exists():
                try:
                    os.replace(saved, agents_root)
                except OSError:
                    pass
        raise
    finally:
        shutil.rmtree(stage, ignore_errors=True)
        if backup is not None:
            shutil.rmtree(backup, ignore_errors=True)


def _all_targets_match(output_dir: Path, payloads: dict[str, bytes]) -> bool:
    for filename, expected in payloads.items():
        target = output_dir / filename
        if not is_regular_file(target):
            return False
        if target.read_bytes() != expected:
            return False
    return True


def _publish_payloads(
    output_dir: Path,
    payloads: dict[str, bytes],
) -> tuple[bool, tuple[str, ...]]:
    if _all_targets_match(output_dir, payloads):
        return False, ()
    output_dir.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".openbot-export-stage-", dir=output_dir))
    warnings: list[str] = []
    committed = False
    try:
        for filename, payload in payloads.items():
            write_bytes_atomic(stage / filename, payload)
        for filename in MANAGED_EXPORT_FILES:
            os.replace(stage / filename, output_dir / filename)
        committed = True
    finally:
        try:
            shutil.rmtree(stage)
        except OSError as exc:
            if not committed:
                raise
            warnings.append(
                f"export committed, but stage cleanup failed at {stage}: {exc}"
            )
    return True, tuple(warnings)


def export_openbot(
    *,
    output_dir: Path | None = None,
    openbot_data_dir: Path | None = None,
    vault_key: str | None = None,
) -> ExportResult:
    resolved_output = (output_dir or current_repository_root()).resolve()
    resolved_data_dir = (openbot_data_dir or default_openbot_data_dir()).expanduser().resolve()
    _preflight_output_dir(resolved_output)

    ignore_matcher = SkillIgnoreMatcher.from_config_dir(resolved_output)
    storage = SafeStorageResolver(vault_key, data_dir=resolved_data_dir)
    shared_skills = index_shared_skills(resolved_output, ignore_matcher=ignore_matcher)
    binding_cache = load_binding_cache(resolved_output, resolved_data_dir)
    db_snapshot = read_database_snapshot(resolved_data_dir / OPENBOT_DB_FILENAME)
    files_snapshot = read_files_snapshot(resolved_data_dir, storage)
    snapshot = build_export_snapshot(
        db_snapshot,
        files_snapshot,
        binding_cache.bindings,
        shared_skills,
        existing_webhook_bindings=binding_cache.webhook_routines,
        ignore_matcher=ignore_matcher,
    )
    payloads = _rendered_payloads(snapshot)
    managed_skills = {
        str(agent["key"]): [str(s) for s in agent.get("skills", [])]
        for agent in snapshot.agents
    }

    binding_tmp, binding_target = stage_binding_write(
        resolved_output,
        resolved_data_dir,
        snapshot.bindings,
        managed_skills=managed_skills,
        webhook_routines=snapshot.webhook_routine_bindings,
    )
    warnings: list[str] = list(snapshot.skill_warnings)
    try:
        payloads_changed, publish_warnings = _publish_payloads(resolved_output, payloads)
        warnings.extend(publish_warnings)
        agents_changed = _publish_agents_dir(
            resolved_output,
            snapshot.agents,
            dict(snapshot.agent_instructions),
        )
        shared_skills_changed = export_shared_skill_updates(
            resolved_output,
            shared_skills,
            snapshot.managed_skill_updates,
            ignore_matcher=ignore_matcher,
        )
        skills_changed = export_cached_skills(
            resolved_output,
            snapshot.cached_skills,
            ignore_matcher=ignore_matcher,
        )
        changed = (
            payloads_changed
            or agents_changed
            or shared_skills_changed
            or skills_changed
        )
        expected_bindings = render_bindings_bytes(
            resolved_data_dir,
            snapshot.bindings,
            managed_skills=managed_skills,
            webhook_routines=snapshot.webhook_routine_bindings,
        )
        bindings_current = (
            is_regular_file(binding_target)
            and binding_target.read_bytes() == expected_bindings
        )
        if not bindings_current:
            commit_staged_binding(binding_tmp, binding_target)
    finally:
        discard_staged_binding(binding_tmp)

    return ExportResult(
        output_dir=resolved_output,
        snapshot=snapshot,
        changed=changed,
        warnings=tuple(warnings),
    )
