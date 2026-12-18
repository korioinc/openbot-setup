from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import tempfile
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .constants import (
    MANAGED_SKILL_FOLDERS,
    OPENBOT_METADATA_DIRNAME,
    SKILLS_CACHE_DIRNAME,
    SKILLS_DIRNAME,
    SKILLS_DISABLED_DIRNAME,
    SKILLS_LOCK_FILENAME,
    SKILL_OWNERSHIP_MARKER,
)
from .errors import ApplyError, ExportError, OpenBotSetupError, PlanError, raise_if_errors
from .filesystem import (
    apply_ownership_tree,
    ensure_directory,
    is_regular_directory,
    is_regular_file,
    write_bytes_atomic,
)
from .skill_ignore import ALWAYS_IGNORED_NAMES, SkillIgnoreMatcher


def _ignored_children(
    entries: Sequence[Path],
    ignore_matcher: SkillIgnoreMatcher | None,
    probe_prefix: str | None,
    parent_rel: str,
) -> frozenset[str]:
    if ignore_matcher is not None:
        return ignore_matcher.ignored_entry_names(probe_prefix, parent_rel, entries)
    return frozenset(entry.name for entry in entries if entry.name in ALWAYS_IGNORED_NAMES)


def index_shared_skills(
    config_dir: Path,
    *,
    ignore_matcher: SkillIgnoreMatcher | None = None,
) -> dict[str, Path]:
    skills_root = config_dir / SKILLS_DIRNAME
    if not skills_root.exists() and not skills_root.is_symlink():
        return {}
    if not is_regular_directory(skills_root):
        raise ExportError(f"skills directory is not a regular directory: {skills_root}")

    matcher = ignore_matcher if ignore_matcher is not None else SkillIgnoreMatcher.from_config_dir(config_dir)
    result: dict[str, Path] = {}
    folded_seen: dict[str, str] = {}
    errors: list[str] = []

    def scan(directory: Path) -> None:
        visible = [
            entry
            for entry in sorted(directory.iterdir(), key=lambda p: p.name)
            if not entry.name.startswith(".")
        ]
        ignored = matcher.ignored_repo_entry_names(directory, visible)
        for entry in visible:
            if entry.name in ignored:
                continue
            if entry.is_symlink():
                errors.append(f"skills directory contains symlink: {entry}")
                continue
            if not is_regular_directory(entry):
                continue
            skill_md = entry / "SKILL.md"
            if skill_md.is_symlink():
                errors.append(f"skill document is a symlink: {skill_md}")
                continue
            if is_regular_file(skill_md):
                slug = unicodedata.normalize("NFC", entry.name)
                if entry.name != slug:
                    errors.append(f"skill directory name must use NFC: {entry.name!r}")
                    continue
                folded = slug.casefold()
                existing_slug = folded_seen.get(folded)
                if existing_slug is not None:
                    errors.append(
                        f"duplicate shared skill slug {slug!r}: {entry} collides with {result[existing_slug]}"
                    )
                    continue
                folded_seen[folded] = slug
                result[slug] = entry
            else:
                scan(entry)

    scan(skills_root)
    raise_if_errors(errors, error_cls=ExportError)
    return {slug: result[slug] for slug in sorted(result.keys())}


def skill_tree_manifest(
    skill_dir: Path,
    *,
    error_cls: type[OpenBotSetupError] = ExportError,
    ignore_matcher: SkillIgnoreMatcher | None = None,
    probe_prefix: str | None = None,
) -> dict[str, str]:
    if not is_regular_directory(skill_dir):
        raise error_cls(f"skill directory is not a regular directory: {skill_dir}")
    manifest: dict[str, str] = {}

    def walk(current: Path, parent_rel: str) -> None:
        entries = sorted(current.iterdir(), key=lambda p: p.name)
        ignored = _ignored_children(entries, ignore_matcher, probe_prefix, parent_rel)
        for entry in entries:
            if entry.name in ignored:
                continue
            if entry.is_symlink():
                raise error_cls(f"skill directory contains symlink: {entry}")
            child_rel = entry.name if not parent_rel else f"{parent_rel}/{entry.name}"
            if is_regular_directory(entry):
                walk(entry, child_rel)
            elif is_regular_file(entry):
                manifest[child_rel] = hashlib.sha256(entry.read_bytes()).hexdigest()
            else:
                raise error_cls(f"unsupported filesystem entry in skill: {entry}")

    walk(skill_dir, "")
    return {k: manifest[k] for k in sorted(manifest.keys())}


def _skill_tree_mtime_ns(
    skill_dir: Path,
    *,
    error_cls: type[OpenBotSetupError] = ExportError,
    ignore_matcher: SkillIgnoreMatcher | None = None,
    probe_prefix: str | None = None,
) -> tuple[int, int]:
    if not is_regular_directory(skill_dir):
        raise error_cls(f"skill directory is not a regular directory: {skill_dir}")
    max_file_ns = 0
    max_dir_ns = skill_dir.stat().st_mtime_ns

    def walk(current: Path, parent_rel: str) -> None:
        nonlocal max_file_ns, max_dir_ns
        entries = sorted(current.iterdir(), key=lambda p: p.name)
        ignored = _ignored_children(entries, ignore_matcher, probe_prefix, parent_rel)
        for entry in entries:
            if entry.name in ignored:
                continue
            if entry.is_symlink():
                raise error_cls(f"skill directory contains symlink: {entry}")
            child_rel = entry.name if not parent_rel else f"{parent_rel}/{entry.name}"
            if is_regular_directory(entry):
                max_dir_ns = max(max_dir_ns, entry.stat().st_mtime_ns)
                walk(entry, child_rel)
            elif is_regular_file(entry):
                max_file_ns = max(max_file_ns, entry.stat().st_mtime_ns)
            else:
                raise error_cls(f"unsupported filesystem entry in skill: {entry}")

    walk(skill_dir, "")
    return max_file_ns, max_dir_ns


@dataclass(frozen=True)
class _ManagedSkillCandidate:
    agent_key: str
    source_dir: Path
    manifest: dict[str, str]
    mtime_key: tuple[int, int]


def resolve_shared_skill_updates(
    managed_occurrences: dict[str, list[tuple[str, Path]]],
    shared_skills: dict[str, Path],
    *,
    error_cls: type[OpenBotSetupError] = ExportError,
    ignore_matcher: SkillIgnoreMatcher | None = None,
) -> tuple[tuple[tuple[str, Path], ...], tuple[str, ...]]:
    updates: list[tuple[str, Path]] = []
    warnings: list[str] = []

    for slug in sorted(managed_occurrences.keys()):
        raw_occurrences = sorted(managed_occurrences[slug], key=lambda item: item[0])
        if not raw_occurrences:
            continue
        probe_prefix = (
            ignore_matcher.shared_skill_prefix(slug, shared_skills[slug])
            if ignore_matcher is not None
            else None
        )
        library_manifest = skill_tree_manifest(
            shared_skills[slug],
            error_cls=error_cls,
            ignore_matcher=ignore_matcher,
            probe_prefix=probe_prefix,
        )
        need_mtime = len(raw_occurrences) > 1
        candidates = [
            _ManagedSkillCandidate(
                agent_key=agent_key,
                source_dir=source_dir,
                manifest=skill_tree_manifest(
                    source_dir,
                    error_cls=error_cls,
                    ignore_matcher=ignore_matcher,
                    probe_prefix=probe_prefix,
                ),
                mtime_key=(
                    _skill_tree_mtime_ns(
                        source_dir,
                        error_cls=error_cls,
                        ignore_matcher=ignore_matcher,
                        probe_prefix=probe_prefix,
                    )
                    if need_mtime
                    else (0, 0)
                ),
            )
            for agent_key, source_dir in raw_occurrences
        ]

        if all(c.manifest == library_manifest for c in candidates):
            continue

        unique_manifests = {tuple(c.manifest.items()) for c in candidates}
        if len(unique_manifests) == 1:
            winner = min(
                candidates,
                key=lambda c: (-c.mtime_key[0], -c.mtime_key[1], c.agent_key),
            )
            updates.append((slug, winner.source_dir))
            if len(candidates) == 1:
                warnings.append(
                    f"managed skill {slug!r} in agent {winner.agent_key!r} differs from library copy; "
                    "library copy overwritten"
                )
            else:
                agents_label = ", ".join(repr(c.agent_key) for c in candidates)
                warnings.append(
                    f"managed skill {slug!r} in agents {agents_label} differs from library copy; "
                    "library copy overwritten"
                )
            continue

        winner = min(
            candidates,
            key=lambda c: (-c.mtime_key[0], -c.mtime_key[1], c.agent_key),
        )
        agents_label = ", ".join(repr(c.agent_key) for c in candidates)
        conflicting_mtimes = [
            c.mtime_key for c in candidates if c.manifest != winner.manifest
        ]
        strictly_newer = all(winner.mtime_key > other for other in conflicting_mtimes)
        winner_desc = (
            f"most recently modified agent {winner.agent_key!r}"
            if strictly_newer
            else f"agent {winner.agent_key!r} (mtime tie)"
        )
        if winner.manifest != library_manifest:
            updates.append((slug, winner.source_dir))
            warnings.append(
                f"managed skill {slug!r} differs across agents ({agents_label}); "
                f"library copy overwritten from {winner_desc}"
            )
        else:
            warnings.append(
                f"managed skill {slug!r} differs across agents ({agents_label}); "
                f"library copy already matches {winner_desc}"
            )

    return tuple(updates), tuple(warnings)


def skill_manifest_digest(manifest: dict[str, str]) -> str:
    payload = json.dumps(
        manifest,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(payload).hexdigest()[:12]


def _has_ownership_marker(skill_dir: Path) -> bool:
    marker = skill_dir / SKILL_OWNERSHIP_MARKER
    return marker.exists() or marker.is_symlink()


def _has_workspace_ownership_marker(workspace: Path, slug: str) -> bool:
    return any(
        _has_ownership_marker(workspace.joinpath(*folder_parts, slug))
        for folder_parts in MANAGED_SKILL_FOLDERS
    )


def _is_locked_skill(slug: str, locked_folded: frozenset[str]) -> bool:
    return unicodedata.normalize("NFC", slug).casefold() in locked_folded


def read_workspace_locked_skill_slugs(
    workspace: Path,
    *,
    error_cls: type[OpenBotSetupError] = PlanError,
) -> frozenset[str]:
    meta_dir = workspace / OPENBOT_METADATA_DIRNAME
    if meta_dir.is_symlink():
        raise error_cls(f"agent metadata path is a symlink: {meta_dir}")
    if not meta_dir.exists():
        return frozenset()
    if not is_regular_directory(meta_dir):
        raise error_cls(f"agent metadata path is not a regular directory: {meta_dir}")
    lock_file = meta_dir / SKILLS_LOCK_FILENAME
    if not lock_file.exists() and not lock_file.is_symlink():
        return frozenset()
    if not is_regular_file(lock_file):
        raise error_cls(f"skills lock path is not a regular file: {lock_file}")
    try:
        payload = json.loads(lock_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise error_cls(f"invalid skills lock file at {lock_file}: {exc}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("skills"), dict):
        raise error_cls(f"unexpected skills lock schema at {lock_file}")
    locked: set[str] = set()
    for entry in payload["skills"].values():
        if not isinstance(entry, dict):
            continue
        slug = entry.get("slug")
        if isinstance(slug, str) and slug:
            locked.add(unicodedata.normalize("NFC", slug).casefold())
        folders = entry.get("folders")
        if isinstance(folders, list):
            for folder in folders:
                if isinstance(folder, str) and folder:
                    locked.add(unicodedata.normalize("NFC", folder).casefold())
    return frozenset(locked)


def classify_workspace_skills(
    workspace_path: str | None,
    shared_skills: dict[str, Path],
    *,
    error_cls: type[OpenBotSetupError] = ExportError,
) -> tuple[dict[str, Path], dict[str, Path]]:
    if not workspace_path:
        return {}, {}
    workspace = Path(workspace_path)
    if not is_regular_directory(workspace):
        return {}, {}
    locked_folded = read_workspace_locked_skill_slugs(workspace, error_cls=error_cls)
    seen: set[str] = set()
    managed: dict[str, Path] = {}
    cached: dict[str, Path] = {}
    for folder_parts in MANAGED_SKILL_FOLDERS:
        skills_root = workspace.joinpath(*folder_parts)
        if not is_regular_directory(skills_root):
            continue
        for entry in sorted(skills_root.iterdir(), key=lambda p: p.name):
            slug = entry.name
            if slug in seen or slug in {".", ".."}:
                continue
            if not is_regular_directory(entry):
                continue
            if _has_workspace_ownership_marker(workspace, slug):
                continue
            if not is_regular_file(entry / "SKILL.md"):
                continue
            seen.add(slug)
            if not _is_locked_skill(slug, locked_folded) and slug in shared_skills:
                managed[slug] = entry
            else:
                cached[slug] = entry
    return (
        {slug: managed[slug] for slug in sorted(managed.keys())},
        {slug: cached[slug] for slug in sorted(cached.keys())},
    )


def workspace_managed_skill_digests(
    workspace_path: str | None,
    candidate_managed_slugs: set[str],
    desired_slugs: set[str],
    *,
    ignore_matcher: SkillIgnoreMatcher | None = None,
    shared_skill_paths: dict[str, Path] | None = None,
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

    locked_folded = read_workspace_locked_skill_slugs(workspace, error_cls=PlanError)
    result: dict[str, str] = {}
    errors: list[str] = []
    for slug in sorted(candidate_managed_slugs):
        if _has_workspace_ownership_marker(workspace, slug):
            if slug in desired_slugs:
                errors.append(
                    f"skill {slug!r} collides with OpenBot-managed skill in {workspace}"
                )
            continue
        if _is_locked_skill(slug, locked_folded):
            if slug in desired_slugs:
                errors.append(
                    f"skill {slug!r} collides with OpenBot-installed skill in {workspace}"
                )
            continue

        agents_dir = workspace / ".agents" / "skills" / slug
        claude_dir = workspace / ".claude" / "skills" / slug
        has_agents = agents_dir.exists() or agents_dir.is_symlink()
        has_claude = claude_dir.exists() or claude_dir.is_symlink()
        if not has_agents and not has_claude:
            continue

        slug_bad = False
        if has_agents and not is_regular_directory(agents_dir):
            errors.append(f"workspace skill path is not a regular directory: {agents_dir}")
            slug_bad = True
        if has_claude and not is_regular_directory(claude_dir):
            errors.append(f"workspace skill path is not a regular directory: {claude_dir}")
            slug_bad = True
        if slug_bad:
            continue

        probe_prefix = (
            ignore_matcher.shared_skill_prefix(slug, (shared_skill_paths or {}).get(slug))
            if ignore_matcher is not None
            else None
        )
        try:
            agents_m = (
                skill_tree_manifest(
                    agents_dir,
                    ignore_matcher=ignore_matcher,
                    probe_prefix=probe_prefix,
                )
                if has_agents
                else None
            )
            claude_m = (
                skill_tree_manifest(
                    claude_dir,
                    ignore_matcher=ignore_matcher,
                    probe_prefix=probe_prefix,
                )
                if has_claude
                else None
            )
        except ExportError as exc:
            errors.extend(exc.errors)
            continue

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
    raise_if_errors(errors, error_cls=PlanError)
    return result


def resolve_agent_workspace_skills(
    workspace_path: str | None,
    *,
    managed_desired_digests: dict[str, str],
    prev_managed_slugs: set[str],
    ignore_matcher: SkillIgnoreMatcher | None = None,
    shared_skill_paths: dict[str, Path] | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    desired_skills = dict(sorted(managed_desired_digests.items()))
    if not workspace_path:
        return {}, desired_skills
    workspace = Path(workspace_path)
    if workspace.is_symlink():
        raise PlanError(f"agent workspace path is a symlink: {workspace}")
    if not workspace.exists():
        return {}, desired_skills
    if not is_regular_directory(workspace):
        raise PlanError(f"agent workspace path is not a regular directory: {workspace}")

    digest_slugs = set(managed_desired_digests.keys()) | prev_managed_slugs
    current_skills = workspace_managed_skill_digests(
        workspace_path,
        digest_slugs,
        set(managed_desired_digests.keys()),
        ignore_matcher=ignore_matcher,
        shared_skill_paths=shared_skill_paths,
    )
    return dict(sorted(current_skills.items())), desired_skills


def _copy_skill_tree(
    source_dir: Path,
    dest_dir: Path,
    *,
    ignore_matcher: SkillIgnoreMatcher | None = None,
    probe_prefix: str | None = None,
) -> None:
    if not is_regular_directory(source_dir):
        raise ExportError(f"skill source is not a regular directory: {source_dir}")
    dest_dir.mkdir(parents=True, exist_ok=True)

    def walk(src: Path, dst: Path, parent_rel: str) -> None:
        dst.mkdir(parents=True, exist_ok=True)
        entries = sorted(src.iterdir(), key=lambda p: p.name)
        ignored = _ignored_children(entries, ignore_matcher, probe_prefix, parent_rel)
        for entry in entries:
            if entry.name in ignored:
                continue
            if entry.is_symlink():
                raise ExportError(f"skill source contains symlink: {entry}")
            target = dst / entry.name
            child_rel = entry.name if not parent_rel else f"{parent_rel}/{entry.name}"
            if is_regular_directory(entry):
                walk(entry, target, child_rel)
            elif is_regular_file(entry):
                shutil.copy2(entry, target)
            else:
                raise ExportError(f"unsupported filesystem entry in skill source: {entry}")

    walk(source_dir, dest_dir, "")


def _tree_bytes_manifest(root: Path) -> list[tuple[str, str, bytes | None]]:
    manifest: list[tuple[str, str, bytes | None]] = []
    for path in sorted(root.rglob("*"), key=lambda p: p.relative_to(root).as_posix()):
        if path.name == ".DS_Store":
            continue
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
    *,
    ignore_matcher: SkillIgnoreMatcher | None = None,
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

    matcher = ignore_matcher if ignore_matcher is not None else SkillIgnoreMatcher.from_config_dir(output_dir)
    skills_root.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".skills-cache-stage-", dir=skills_root))
    backup: Path | None = None
    moved_old = False
    committed = False
    try:
        for agent_key, slug, source_dir in cached_entries:
            probe_prefix = matcher.cached_skill_prefix(slug)
            _copy_skill_tree(
                source_dir,
                stage / agent_key / "skills" / slug,
                ignore_matcher=matcher,
                probe_prefix=probe_prefix,
            )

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


def export_shared_skill_updates(
    output_dir: Path,
    shared_skills: dict[str, Path],
    updates: Sequence[tuple[str, Path]],
    *,
    ignore_matcher: SkillIgnoreMatcher | None = None,
) -> bool:
    if not updates:
        return False

    skills_root = output_dir / SKILLS_DIRNAME
    if not is_regular_directory(skills_root):
        raise ExportError(f"skills path is not a regular directory: {skills_root}")
    resolved_skills_root = skills_root.resolve()
    matcher = ignore_matcher if ignore_matcher is not None else SkillIgnoreMatcher.from_config_dir(output_dir)

    resolved_targets: list[tuple[str, Path, Path, str | None]] = []
    seen_slugs: set[str] = set()
    for slug, source_dir in updates:
        if slug in seen_slugs:
            raise ExportError(f"duplicate shared skill update for {slug!r}")
        seen_slugs.add(slug)
        target_dir = shared_skills.get(slug)
        if target_dir is None:
            raise ExportError(f"shared skill {slug!r} not found in library")
        if not is_regular_directory(target_dir):
            raise ExportError(f"shared skill target is not a regular directory: {target_dir}")
        if not is_regular_directory(target_dir.parent):
            raise ExportError(f"shared skill parent is not a regular directory: {target_dir.parent}")
        resolved_target = target_dir.resolve()
        if resolved_target == resolved_skills_root or not resolved_target.is_relative_to(
            resolved_skills_root
        ):
            raise ExportError(f"shared skill target escapes skills directory: {target_dir}")
        if not is_regular_directory(source_dir):
            raise ExportError(f"skill source is not a regular directory: {source_dir}")
        probe_prefix = matcher.shared_skill_prefix(slug, target_dir)
        if skill_tree_manifest(
            source_dir,
            ignore_matcher=matcher,
            probe_prefix=probe_prefix,
        ) == skill_tree_manifest(
            target_dir,
            ignore_matcher=matcher,
            probe_prefix=probe_prefix,
        ):
            continue
        resolved_targets.append((slug, source_dir, target_dir, probe_prefix))

    if not resolved_targets:
        return False

    stage_dirs: list[Path] = []
    backup_dirs: list[Path] = []
    staged_entries: list[tuple[Path, Path]] = []
    swapped: list[tuple[Path, Path, Path]] = []
    committed = False
    try:
        for _slug, source_dir, target_dir, probe_prefix in resolved_targets:
            stage = Path(tempfile.mkdtemp(prefix=".skill-stage-", dir=target_dir.parent))
            stage_dirs.append(stage)
            staged_skill = stage / target_dir.name
            _copy_skill_tree(
                source_dir,
                staged_skill,
                ignore_matcher=matcher,
                probe_prefix=probe_prefix,
            )
            staged_entries.append((staged_skill, target_dir))

        for staged_skill, target_dir in staged_entries:
            backup = Path(tempfile.mkdtemp(prefix=".skill-backup-", dir=target_dir.parent))
            backup_dirs.append(backup)
            saved = backup / target_dir.name
            os.replace(target_dir, saved)
            swapped.append((backup, saved, target_dir))
            os.replace(staged_skill, target_dir)

        committed = True
        return True
    except Exception:
        if not committed:
            for backup, saved, target_dir in reversed(swapped):
                if saved.exists():
                    try:
                        if target_dir.exists():
                            os.replace(target_dir, backup / ".rollback-discard")
                        os.replace(saved, target_dir)
                    except OSError:
                        pass
        raise
    finally:
        for stage in stage_dirs:
            shutil.rmtree(stage, ignore_errors=True)
        for backup in backup_dirs:
            shutil.rmtree(backup, ignore_errors=True)


def _replace_skill_dir_atomic(
    skills_root: Path,
    slug: str,
    source_dir: Path,
    *,
    owner: tuple[int, int] | None = None,
    ignore_matcher: SkillIgnoreMatcher | None = None,
    probe_prefix: str | None = None,
) -> None:
    target = skills_root / slug
    stage = Path(tempfile.mkdtemp(prefix=".skill-stage-", dir=skills_root))
    backup: Path | None = None
    moved_old = False
    committed = False
    try:
        staged_skill = stage / slug
        _copy_skill_tree(
            source_dir,
            staged_skill,
            ignore_matcher=ignore_matcher,
            probe_prefix=probe_prefix,
        )
        apply_ownership_tree(staged_skill, owner)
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


def _collect_tracked_skill_tree(
    root: Path,
    *,
    error_cls: type[OpenBotSetupError],
    ignore_matcher: SkillIgnoreMatcher | None,
    probe_prefix: str | None,
) -> tuple[set[str], dict[str, Path]]:
    if not is_regular_directory(root):
        raise error_cls(f"skill directory is not a regular directory: {root}")
    tracked_dirs: set[str] = set()
    tracked_files: dict[str, Path] = {}

    def walk(current: Path, parent_rel: str) -> None:
        entries = sorted(current.iterdir(), key=lambda p: p.name)
        ignored = _ignored_children(entries, ignore_matcher, probe_prefix, parent_rel)
        for entry in entries:
            if entry.name in ignored:
                continue
            if entry.is_symlink():
                raise error_cls(f"skill directory contains symlink: {entry}")
            child_rel = entry.name if not parent_rel else f"{parent_rel}/{entry.name}"
            if is_regular_directory(entry):
                tracked_dirs.add(child_rel)
                walk(entry, child_rel)
            elif is_regular_file(entry):
                tracked_files[child_rel] = entry
            else:
                raise error_cls(f"unsupported filesystem entry in skill: {entry}")

    walk(root, "")
    return tracked_dirs, tracked_files


def _ensure_skill_subdir(
    target_root: Path,
    rel_dir: str,
    *,
    owner: tuple[int, int] | None = None,
) -> None:
    current = target_root
    for part in Path(rel_dir).parts:
        current = current / part
        if current.is_symlink() or (current.exists() and not is_regular_directory(current)):
            current.unlink()
    ensure_directory(target_root / rel_dir, owner=owner)


def _sync_existing_skill_dir(
    target: Path,
    source_dir: Path,
    *,
    owner: tuple[int, int] | None = None,
    ignore_matcher: SkillIgnoreMatcher | None = None,
    probe_prefix: str | None = None,
) -> None:
    source_dirs, source_files = _collect_tracked_skill_tree(
        source_dir,
        error_cls=ApplyError,
        ignore_matcher=ignore_matcher,
        probe_prefix=probe_prefix,
    )
    target_dirs, target_files = _collect_tracked_skill_tree(
        target,
        error_cls=ApplyError,
        ignore_matcher=ignore_matcher,
        probe_prefix=probe_prefix,
    )

    for rel_dir in sorted(source_dirs):
        _ensure_skill_subdir(target, rel_dir, owner=owner)

    for rel, src_file in sorted(source_files.items()):
        parent_rel = Path(rel).parent.as_posix()
        if parent_rel != ".":
            _ensure_skill_subdir(target, parent_rel, owner=owner)
        dst_file = target / rel
        if is_regular_directory(dst_file):
            shutil.rmtree(dst_file)
        elif dst_file.is_symlink():
            dst_file.unlink()
        src_bytes = src_file.read_bytes()
        src_mode = stat.S_IMODE(src_file.stat().st_mode)
        if (
            is_regular_file(dst_file)
            and dst_file.read_bytes() == src_bytes
            and stat.S_IMODE(dst_file.stat().st_mode) == src_mode
        ):
            continue
        write_bytes_atomic(dst_file, src_bytes, mode=src_mode, owner=owner)

    for rel in sorted(set(target_files.keys()) - set(source_files.keys())):
        (target / rel).unlink()

    for rel in sorted(
        target_dirs - source_dirs,
        key=lambda path: (path.count("/"), path),
        reverse=True,
    ):
        dir_path = target / rel
        if is_regular_directory(dir_path) and not any(dir_path.iterdir()):
            dir_path.rmdir()


def sync_agent_workspace_skills(
    workspace_path: Path,
    desired_managed: dict[str, Path],
    prev_managed_slugs: set[str],
    *,
    owner: tuple[int, int] | None = None,
    ignore_matcher: SkillIgnoreMatcher | None = None,
) -> None:
    if workspace_path.exists() or workspace_path.is_symlink():
        if not is_regular_directory(workspace_path):
            raise ApplyError(f"agent workspace path is not a regular directory: {workspace_path}")
    else:
        if not desired_managed:
            return
        ensure_directory(workspace_path, owner=owner)

    if not desired_managed and not prev_managed_slugs:
        return

    locked_folded = read_workspace_locked_skill_slugs(workspace_path, error_cls=ApplyError)
    for slug in sorted(desired_managed.keys()):
        if _is_locked_skill(slug, locked_folded):
            raise ApplyError(
                f"cannot overwrite OpenBot-installed skill {slug!r} in {workspace_path}"
            )
        for folder_parts in MANAGED_SKILL_FOLDERS:
            target = workspace_path.joinpath(*folder_parts, slug)
            if _has_ownership_marker(target):
                raise ApplyError(
                    f"cannot overwrite OpenBot-managed skill {slug!r} at {target}"
                )

    remove_slugs = prev_managed_slugs - set(desired_managed.keys())
    removable_slugs = {
        slug
        for slug in remove_slugs
        if not _is_locked_skill(slug, locked_folded)
        and not _has_workspace_ownership_marker(workspace_path, slug)
    }

    for folder_parts in MANAGED_SKILL_FOLDERS:
        skills_root = workspace_path.joinpath(*folder_parts)
        if skills_root.exists() or skills_root.is_symlink():
            if not is_regular_directory(skills_root):
                raise ApplyError(f"agent skills root is not a regular directory: {skills_root}")
        elif not desired_managed:
            continue

        for slug, source_dir in sorted(desired_managed.items()):
            ensure_directory(skills_root, owner=owner)
            target = skills_root / slug
            probe_prefix = (
                ignore_matcher.shared_skill_prefix(slug, source_dir)
                if ignore_matcher is not None
                else None
            )
            if target.exists() or target.is_symlink():
                if not is_regular_directory(target):
                    raise ApplyError(f"target skill path is not a regular directory: {target}")
                if skill_tree_manifest(
                    target,
                    error_cls=ApplyError,
                    ignore_matcher=ignore_matcher,
                    probe_prefix=probe_prefix,
                ) == skill_tree_manifest(
                    source_dir,
                    error_cls=ApplyError,
                    ignore_matcher=ignore_matcher,
                    probe_prefix=probe_prefix,
                ):
                    continue
                _sync_existing_skill_dir(
                    target,
                    source_dir,
                    owner=owner,
                    ignore_matcher=ignore_matcher,
                    probe_prefix=probe_prefix,
                )
            else:
                _replace_skill_dir_atomic(
                    skills_root,
                    slug,
                    source_dir,
                    owner=owner,
                    ignore_matcher=ignore_matcher,
                    probe_prefix=probe_prefix,
                )

        for stale_slug in sorted(removable_slugs):
            target = skills_root / stale_slug
            if not is_regular_directory(target):
                continue
            if _has_ownership_marker(target):
                continue
            shutil.rmtree(target)

    if removable_slugs:
        meta_dir = workspace_path / OPENBOT_METADATA_DIRNAME
        disabled_root = meta_dir / SKILLS_DISABLED_DIRNAME
        if is_regular_directory(meta_dir) and is_regular_directory(disabled_root):
            for stale_slug in sorted(removable_slugs):
                disabled_target = disabled_root / stale_slug
                if not is_regular_directory(disabled_target):
                    continue
                if _has_ownership_marker(disabled_target):
                    continue
                shutil.rmtree(disabled_target)
