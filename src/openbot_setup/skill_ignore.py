from __future__ import annotations

import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from .constants import SKILLS_DIRNAME

ALWAYS_IGNORED_NAMES = frozenset({".DS_Store"})


@dataclass
class SkillIgnoreMatcher:
    git_root: Path | None = None
    config_rel: Path | None = None
    _ignored_cache: dict[str, bool] = field(default_factory=dict, repr=False, compare=False)
    _prefix_cache: dict[tuple[str, str], str | None] = field(
        default_factory=dict,
        repr=False,
        compare=False,
    )
    _skills_dir_ignored: bool | None = field(default=None, repr=False, compare=False)

    @classmethod
    def from_config_dir(cls, config_dir: Path) -> SkillIgnoreMatcher:
        resolved = config_dir.expanduser().resolve()
        existing = resolved
        while not existing.exists():
            parent = existing.parent
            if parent == existing:
                return cls()
            existing = parent
        if not any((candidate / ".git").exists() for candidate in (existing, *existing.parents)):
            return cls()
        try:
            proc = subprocess.run(
                ["git", "-c", "safe.directory=*", "-C", str(existing), "rev-parse", "--show-toplevel"],
                capture_output=True,
                check=False,
            )
        except OSError:
            return cls()
        if proc.returncode != 0:
            return cls()
        raw_root = proc.stdout.decode("utf-8", errors="replace").strip()
        if not raw_root:
            return cls()
        git_root = Path(raw_root).resolve()
        if not resolved.is_relative_to(git_root):
            return cls()
        return cls(git_root=git_root, config_rel=resolved.relative_to(git_root))

    @property
    def enabled(self) -> bool:
        return self.git_root is not None and self.config_rel is not None

    def _check_probes(self, probes: Sequence[str]) -> None:
        missing = [probe for probe in dict.fromkeys(probes) if probe not in self._ignored_cache]
        if not missing or self.git_root is None:
            return
        payload = b"\x00".join(probe.encode("utf-8") for probe in missing) + b"\x00"
        try:
            proc = subprocess.run(
                ["git", "-c", "safe.directory=*", "-C", str(self.git_root), "check-ignore", "--stdin", "-z"],
                input=payload,
                capture_output=True,
                check=False,
            )
        except OSError:
            for probe in missing:
                self._ignored_cache[probe] = False
            return
        if proc.returncode not in (0, 1):
            for probe in missing:
                self._ignored_cache[probe] = False
            return
        ignored = {
            item.decode("utf-8", errors="surrogateescape")
            for item in proc.stdout.split(b"\x00")
            if item
        }
        for probe in missing:
            self._ignored_cache[probe] = probe in ignored

    def _is_probe_ignored(self, probe: str) -> bool:
        self._check_probes((probe,))
        return self._ignored_cache[probe]

    def _resolve_probe_prefix(self, candidate: str, slug: str) -> str | None:
        key = (candidate, slug)
        if key in self._prefix_cache:
            return self._prefix_cache[key]
        candidate_probe = f"{candidate}/SKILL.md"
        slug_probe = f"{slug}/SKILL.md"
        self._check_probes((candidate_probe, slug_probe))
        if not self._ignored_cache[candidate_probe]:
            result: str | None = candidate
        elif not self._ignored_cache[slug_probe]:
            result = slug
        else:
            result = None
        self._prefix_cache[key] = result
        return result

    def shared_skill_prefix(self, slug: str, repo_skill_dir: Path | None = None) -> str | None:
        if not self.enabled:
            return None
        assert self.git_root is not None and self.config_rel is not None
        if repo_skill_dir is not None:
            resolved = repo_skill_dir.resolve()
            if resolved.is_relative_to(self.git_root):
                candidate = resolved.relative_to(self.git_root).as_posix()
            else:
                candidate = (self.config_rel / SKILLS_DIRNAME / slug).as_posix()
        else:
            candidate = (self.config_rel / SKILLS_DIRNAME / slug).as_posix()
        return self._resolve_probe_prefix(candidate, slug)

    def cached_skill_prefix(self, slug: str) -> str | None:
        return self.shared_skill_prefix(slug, None)

    @staticmethod
    def _entry_probes(prefix: str, parent_rel: str, entry: Path) -> tuple[str, ...]:
        child_rel = entry.name if not parent_rel else f"{parent_rel}/{entry.name}"
        base = f"{prefix}/{child_rel}" if prefix else child_rel
        if entry.is_symlink():
            return (f"{base}/", base) if entry.is_dir() else (base, f"{base}/")
        if entry.is_dir():
            return (f"{base}/",)
        return (base,)

    def ignored_entry_names(
        self,
        probe_prefix: str | None,
        parent_rel: str,
        entries: Sequence[Path],
    ) -> frozenset[str]:
        ignored = {entry.name for entry in entries if entry.name in ALWAYS_IGNORED_NAMES}
        if not self.enabled or probe_prefix is None:
            return frozenset(ignored)
        probes_by_name: dict[str, tuple[str, ...]] = {}
        for entry in entries:
            if entry.name in ignored:
                continue
            if not parent_rel and entry.name == "SKILL.md":
                continue
            probes_by_name[entry.name] = self._entry_probes(probe_prefix, parent_rel, entry)
        if not probes_by_name:
            return frozenset(ignored)
        self._check_probes([probe for probes in probes_by_name.values() for probe in probes])
        for name, probes in probes_by_name.items():
            if any(self._ignored_cache.get(probe, False) for probe in probes):
                ignored.add(name)
        return frozenset(ignored)

    def ignored_repo_entry_names(
        self,
        directory: Path,
        entries: Sequence[Path],
    ) -> frozenset[str]:
        ignored = {entry.name for entry in entries if entry.name in ALWAYS_IGNORED_NAMES}
        if not self.enabled:
            return frozenset(ignored)
        assert self.git_root is not None and self.config_rel is not None
        if self._skills_dir_ignored is None:
            skills_probe = f"{(self.config_rel / SKILLS_DIRNAME).as_posix()}/__openbot_probe__/SKILL.md"
            self._skills_dir_ignored = self._is_probe_ignored(skills_probe)
        if self._skills_dir_ignored:
            return frozenset(ignored)
        resolved_dir = directory.resolve()
        if not resolved_dir.is_relative_to(self.git_root):
            return frozenset(ignored)
        dir_rel = resolved_dir.relative_to(self.git_root).as_posix()
        prefix = "" if dir_rel == "." else dir_rel
        probes_by_name: dict[str, tuple[str, ...]] = {}
        for entry in entries:
            if entry.name in ignored:
                continue
            probes_by_name[entry.name] = self._entry_probes(prefix, "", entry)
        if not probes_by_name:
            return frozenset(ignored)
        self._check_probes([probe for probes in probes_by_name.values() for probe in probes])
        for name, probes in probes_by_name.items():
            if any(self._ignored_cache.get(probe, False) for probe in probes):
                ignored.add(name)
        return frozenset(ignored)
