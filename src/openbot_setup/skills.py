from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import unicodedata
from collections.abc import Sequence
from pathlib import Path

from .constants import (
    MANAGED_SKILL_FOLDERS,
    SKILLS_CACHE_DIRNAME,
    SKILLS_DIRNAME,
    SKILL_CACHED_PREFIX,
    SKILL_OWNERSHIP_MARKER,
)
from .errors import ApplyError, ExportError, PlanError
from .filesystem import is_regular_directory, is_regular_file


def index_shared_skills(config_dir: Path) -> dict[str, Path]:
    skills_root = config_dir / SKILLS_DIRNAME
    if not skills_root.exists() and not skills_root.is_symlink():
        return {}
    if not is_regular_directory(skills_root):
        raise ExportError(f"skills directory is not a regular directory: {skills_root}")

    result: dict[str, Path] = {}
    folded_seen: dict[str, str] = {}

    def scan(directory: Path) -> None:
        for entry in sorted(directory.iterdir(), key=lambda p: p.name):
            if entry.name.startswith("."):
                continue
            if entry.is_symlink():
                raise ExportError(f"skills directory contains symlink: {entry}")
            if not is_regular_directory(entry):
                continue
            skill_md = entry / "SKILL.md"
            if skill_md.is_symlink():
                raise ExportError(f"skill document is a symlink: {skill_md}")
            if is_regular_file(skill_md):
                slug = unicodedata.normalize("NFC", entry.name)
                if entry.name != slug:
                    raise ExportError(f"skill directory name must use NFC: {entry.name!r}")
                folded = slug.casefold()
                existing_slug = folded_seen.get(folded)
                if existing_slug is not None:
                    raise ExportError(
                        f"duplicate shared skill slug {slug!r}: {entry} collides with {result[existing_slug]}"
                    )
                folded_seen[folded] = slug
                result[slug] = entry
            else:
                scan(entry)

    scan(skills_root)
    return {slug: result[slug] for slug in sorted(result.keys())}


def skill_tree_manifest(skill_dir: Path) -> dict[str, str]:
    if not is_regular_directory(skill_dir):
        raise ExportError(f"skill directory is not a regular directory: {skill_dir}")
    manifest: dict[str, str] = {}

    def walk(current: Path) -> None:
        for entry in sorted(current.iterdir(), key=lambda p: p.name):
            if entry.name == ".DS_Store":
                continue
            if entry.is_symlink():
                raise ExportError(f"skill directory contains symlink: {entry}")
            if is_regular_directory(entry):
                walk(entry)
            elif is_regular_file(entry):
                rel = entry.relative_to(skill_dir).as_posix()
                manifest[rel] = hashlib.sha256(entry.read_bytes()).hexdigest()
            else:
                raise ExportError(f"unsupported filesystem entry in skill: {entry}")

    walk(skill_dir)
    return {k: manifest[k] for k in sorted(manifest.keys())}


def skill_manifest_digest(manifest: dict[str, str]) -> str:
    payload = json.dumps(
        manifest,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(payload).hexdigest()[:12]


def parse_cached_skill_ref(ref: str) -> str:
    if not ref.startswith(SKILL_CACHED_PREFIX) or "\\" in ref:
        raise PlanError(f"invalid cached skill reference {ref!r}")
    parts = ref.split("/")
    if len(parts) != 4 or parts[0] != ".cache" or parts[2] != "skills":
        raise PlanError(f"invalid cached skill reference {ref!r}")
    agent_part = parts[1]
    slug = parts[3]
    if not agent_part or agent_part in {".", ".."}:
        raise PlanError(f"invalid cached skill reference {ref!r}")
    if not slug or slug in {".", ".."}:
        raise PlanError(f"invalid cached skill reference {ref!r}")
    if unicodedata.normalize("NFC", slug) != slug:
        raise PlanError(f"cached skill slug must use NFC normalization: {slug!r}")
    return slug


def discover_workspace_skill_dirs(workspace_path: str | None) -> dict[str, Path]:
    if not workspace_path:
        return {}
    workspace = Path(workspace_path)
    if not is_regular_directory(workspace):
        return {}
    discovered: dict[str, Path] = {}
    for folder_parts in MANAGED_SKILL_FOLDERS:
        skills_root = workspace.joinpath(*folder_parts)
        if not is_regular_directory(skills_root):
            continue
        for entry in sorted(skills_root.iterdir(), key=lambda p: p.name):
            slug = entry.name
            if slug in discovered or slug in {".", ".."}:
                continue
            if not is_regular_directory(entry):
                continue
            if _has_ownership_marker(workspace / ".agents" / "skills" / slug) or _has_ownership_marker(
                workspace / ".claude" / "skills" / slug
            ):
                continue
            if not is_regular_file(entry / "SKILL.md"):
                continue
            discovered[slug] = entry
    return {slug: discovered[slug] for slug in sorted(discovered.keys())}


def _has_ownership_marker(skill_dir: Path) -> bool:
    marker = skill_dir / SKILL_OWNERSHIP_MARKER
    return marker.exists() or marker.is_symlink()


def workspace_managed_skill_digests(
    workspace_path: str | None,
    candidate_managed_slugs: set[str],
    desired_slugs: set[str],
) -> dict[str, str]:
    if not workspace_path or not candidate_managed_slugs:
        return {}
    workspace = Path(workspace_path)
    if workspace.is_symlink():
        raise PlanError(f"agent workspace path is a symlink: {workspace}")
    if not workspace.exists():
        return {}
    if not is_regular_directory(workspace):
        raise PlanError(f"agent workspace path is not a regular directory: {workspace}")

    result: dict[str, str] = {}
    for slug in sorted(candidate_managed_slugs):
        agents_dir = workspace / ".agents" / "skills" / slug
        claude_dir = workspace / ".claude" / "skills" / slug
        if _has_ownership_marker(agents_dir) or _has_ownership_marker(claude_dir):
            if slug in desired_slugs:
                raise PlanError(
                    f"skill {slug!r} collides with OpenBot-managed skill in {workspace}"
                )
            continue

        has_agents = agents_dir.exists() or agents_dir.is_symlink()
        has_claude = claude_dir.exists() or claude_dir.is_symlink()
        if not has_agents and not has_claude:
            continue

        if has_agents and not is_regular_directory(agents_dir):
            raise PlanError(f"workspace skill path is not a regular directory: {agents_dir}")
        if has_claude and not is_regular_directory(claude_dir):
            raise PlanError(f"workspace skill path is not a regular directory: {claude_dir}")

        try:
            agents_m = skill_tree_manifest(agents_dir) if has_agents else None
            claude_m = skill_tree_manifest(claude_dir) if has_claude else None
        except ExportError as exc:
            raise PlanError(str(exc)) from exc

        if agents_m is not None and claude_m is not None and agents_m == claude_m:
            result[slug] = skill_manifest_digest(agents_m)
        else:
            partial_payload = json.dumps(
                {"agents": agents_m, "claude": claude_m},
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            result[slug] = "sha256:partial-" + hashlib.sha256(partial_payload).hexdigest()[:12]
    return result


def resolve_agent_workspace_skills(
    workspace_path: str | None,
    *,
    managed_desired_digests: dict[str, str],
    cached_desired_slugs: set[str],
    prev_managed_slugs: set[str],
) -> tuple[dict[str, str], dict[str, str]]:
    desired_skills = dict(managed_desired_digests)
    if not workspace_path:
        return {}, dict(sorted(desired_skills.items()))
    workspace = Path(workspace_path)
    if workspace.is_symlink():
        raise PlanError(f"agent workspace path is a symlink: {workspace}")
    if not workspace.exists():
        return {}, dict(sorted(desired_skills.items()))
    if not is_regular_directory(workspace):
        raise PlanError(f"agent workspace path is not a regular directory: {workspace}")

    digest_slugs = set(managed_desired_digests.keys()) | (prev_managed_slugs - cached_desired_slugs)
    current_skills = workspace_managed_skill_digests(
        workspace_path,
        digest_slugs,
        set(managed_desired_digests.keys()),
    )
    discovered = discover_workspace_skill_dirs(workspace_path)
    for slug in sorted(discovered.keys()):
        if slug not in current_skills:
            current_skills[slug] = "cached"
        if slug in cached_desired_slugs:
            desired_skills[slug] = "cached"
    return dict(sorted(current_skills.items())), dict(sorted(desired_skills.items()))


def _copy_skill_tree(source_dir: Path, dest_dir: Path) -> None:
    if not is_regular_directory(source_dir):
        raise ExportError(f"skill source is not a regular directory: {source_dir}")
    dest_dir.mkdir(parents=True, exist_ok=True)
    for entry in sorted(source_dir.iterdir(), key=lambda p: p.name):
        if entry.name == ".DS_Store":
            continue
        if entry.is_symlink():
            raise ExportError(f"skill source contains symlink: {entry}")
        target = dest_dir / entry.name
        if is_regular_directory(entry):
            _copy_skill_tree(entry, target)
        elif is_regular_file(entry):
            shutil.copy2(entry, target)
        else:
            raise ExportError(f"unsupported filesystem entry in skill source: {entry}")


def _tree_bytes_manifest(root: Path) -> list[tuple[str, str, bytes | None]]:
    manifest: list[tuple[str, str, bytes | None]] = []
    for path in sorted(root.rglob("*"), key=lambda p: p.relative_to(root).as_posix()):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            raise ExportError(f"skill tree contains symlink: {path}")
        if path.is_dir():
            manifest.append((rel, "dir", None))
        elif path.is_file():
            manifest.append((rel, "file", path.read_bytes()))
        else:
            raise ExportError(f"skill tree contains unsupported entry: {path}")
    return manifest


def export_cached_skills(
    output_dir: Path,
    cached_entries: Sequence[tuple[str, str, Path]],
) -> bool:
    skills_root = output_dir / SKILLS_DIRNAME
    if skills_root.exists() or skills_root.is_symlink():
        if not is_regular_directory(skills_root):
            raise ExportError(f"skills path is not a regular directory: {skills_root}")
    cache_root = skills_root / SKILLS_CACHE_DIRNAME
    if cache_root.exists() or cache_root.is_symlink():
        if not is_regular_directory(cache_root):
            raise ExportError(f"skills cache path is not a regular directory: {cache_root}")

    if not cached_entries:
        if cache_root.exists():
            shutil.rmtree(cache_root)
            return True
        return False

    skills_root.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".skills-cache-stage-", dir=skills_root))
    backup: Path | None = None
    moved_old = False
    committed = False
    try:
        for agent_key, slug, source_dir in cached_entries:
            _copy_skill_tree(source_dir, stage / agent_key / "skills" / slug)

        if cache_root.exists() and _tree_bytes_manifest(stage) == _tree_bytes_manifest(cache_root):
            return False

        if cache_root.exists():
            backup = Path(tempfile.mkdtemp(prefix=".skills-cache-backup-", dir=skills_root))
            os.replace(cache_root, backup / SKILLS_CACHE_DIRNAME)
            moved_old = True
        os.replace(stage, cache_root)
        committed = True
        return True
    except Exception:
        if not committed and moved_old and backup is not None:
            saved = backup / SKILLS_CACHE_DIRNAME
            if saved.exists() and not cache_root.exists():
                try:
                    os.replace(saved, cache_root)
                except OSError:
                    pass
        raise
    finally:
        shutil.rmtree(stage, ignore_errors=True)
        if backup is not None:
            shutil.rmtree(backup, ignore_errors=True)


def _replace_skill_dir_atomic(skills_root: Path, slug: str, source_dir: Path) -> None:
    target = skills_root / slug
    stage = Path(tempfile.mkdtemp(prefix=".skill-stage-", dir=skills_root))
    backup: Path | None = None
    moved_old = False
    committed = False
    try:
        staged_skill = stage / slug
        _copy_skill_tree(source_dir, staged_skill)
        if target.exists():
            backup = Path(tempfile.mkdtemp(prefix=".skill-backup-", dir=skills_root))
            os.replace(target, backup / slug)
            moved_old = True
        os.replace(staged_skill, target)
        committed = True
    except Exception:
        if not committed and moved_old and backup is not None:
            saved = backup / slug
            if saved.exists() and not target.exists():
                try:
                    os.replace(saved, target)
                except OSError:
                    pass
        raise
    finally:
        shutil.rmtree(stage, ignore_errors=True)
        if backup is not None:
            shutil.rmtree(backup, ignore_errors=True)


def _prune_workspace_skills_lock(workspace_path: Path, removed_slugs: set[str]) -> None:
    if not removed_slugs:
        return
    meta_dir = workspace_path / ".openbot"
    if meta_dir.is_symlink():
        raise ApplyError(f"agent metadata path is a symlink: {meta_dir}")
    if not meta_dir.exists():
        return
    if not is_regular_directory(meta_dir):
        raise ApplyError(f"agent metadata path is not a regular directory: {meta_dir}")
    lock_file = meta_dir / "skills-lock.json"
    if not lock_file.exists() and not lock_file.is_symlink():
        return
    if not is_regular_file(lock_file):
        raise ApplyError(f"skills lock path is not a regular file: {lock_file}")
    try:
        payload = json.loads(lock_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ApplyError(f"invalid skills lock file at {lock_file}: {exc}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("skills"), dict):
        raise ApplyError(f"unexpected skills lock schema at {lock_file}")
    skills_map = payload["skills"]
    keys_to_delete = [
        key
        for key, entry in skills_map.items()
        if isinstance(entry, dict)
        and (
            entry.get("slug") in removed_slugs
            or (
                isinstance(entry.get("folders"), list)
                and any(isinstance(folder, str) and folder in removed_slugs for folder in entry["folders"])
            )
        )
    ]
    if not keys_to_delete:
        return
    for key in keys_to_delete:
        del skills_map[key]
    rendered = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=".skills-lock-", suffix=".tmp", dir=meta_dir)
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "wb") as handle:
            handle.write(rendered)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, lock_file)
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def sync_agent_workspace_skills(
    workspace_path: Path,
    desired_managed: dict[str, Path],
    keep_cached_slugs: set[str],
    prev_managed_slugs: set[str],
) -> None:
    if workspace_path.exists() or workspace_path.is_symlink():
        if not is_regular_directory(workspace_path):
            raise ApplyError(f"agent workspace path is not a regular directory: {workspace_path}")
    else:
        if not desired_managed:
            return
        workspace_path.mkdir(parents=True, exist_ok=True)

    keep_slugs = set(desired_managed.keys()) | keep_cached_slugs
    discovered_slugs = set(discover_workspace_skill_dirs(str(workspace_path)).keys())
    remove_slugs = (discovered_slugs | prev_managed_slugs) - keep_slugs

    for folder_parts in MANAGED_SKILL_FOLDERS:
        skills_root = workspace_path.joinpath(*folder_parts)
        if skills_root.exists() or skills_root.is_symlink():
            if not is_regular_directory(skills_root):
                raise ApplyError(f"agent skills root is not a regular directory: {skills_root}")
        elif not desired_managed:
            continue

        for slug, source_dir in sorted(desired_managed.items()):
            skills_root.mkdir(parents=True, exist_ok=True)
            target = skills_root / slug
            if _has_ownership_marker(target):
                raise ApplyError(f"cannot overwrite OpenBot-managed skill {slug!r} at {target}")
            if target.exists() or target.is_symlink():
                if not is_regular_directory(target):
                    raise ApplyError(f"target skill path is not a regular directory: {target}")
                if skill_tree_manifest(target) == skill_tree_manifest(source_dir):
                    continue
            _replace_skill_dir_atomic(skills_root, slug, source_dir)

        for stale_slug in sorted(remove_slugs):
            target = skills_root / stale_slug
            if not is_regular_directory(target):
                continue
            if _has_ownership_marker(target):
                continue
            shutil.rmtree(target)

    if remove_slugs:
        meta_dir = workspace_path / ".openbot"
        disabled_root = meta_dir / "skills-disabled"
        if is_regular_directory(meta_dir) and is_regular_directory(disabled_root):
            for stale_slug in sorted(remove_slugs):
                disabled_target = disabled_root / stale_slug
                if not is_regular_directory(disabled_target):
                    continue
                if _has_ownership_marker(disabled_target):
                    continue
                shutil.rmtree(disabled_target)
        _prune_workspace_skills_lock(workspace_path, remove_slugs)
