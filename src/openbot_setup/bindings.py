from __future__ import annotations

import json
import os
import stat
import tempfile
import unicodedata
from collections.abc import Sequence
from pathlib import Path

from .constants import (
    BINDING_CACHE_DIRNAME,
    BINDING_FILENAME,
    BINDING_RESOURCE_TYPES,
    BINDING_SCHEMA_VERSION,
)
from .domain import ResourceBinding
from .errors import ExportError
from .filesystem import is_regular_directory, is_regular_file, read_json_file


def binding_path(config_dir: Path) -> Path:
    return config_dir / BINDING_CACHE_DIRNAME / BINDING_FILENAME


def _canonical_openbot_dir(openbot_dir: Path) -> str:
    return openbot_dir.expanduser().resolve().as_posix()


def load_binding_state(
    config_dir: Path,
    openbot_dir: Path,
) -> tuple[tuple[ResourceBinding, ...], dict[str, tuple[str, ...]]]:
    cache_dir = config_dir / BINDING_CACHE_DIRNAME
    if cache_dir.exists() or cache_dir.is_symlink():
        if not is_regular_directory(cache_dir):
            raise ExportError(f"binding cache root is not a regular directory: {cache_dir}")
    else:
        return (), {}

    path = cache_dir / BINDING_FILENAME
    if not path.exists() and not path.is_symlink():
        return (), {}

    raw = read_json_file(path, BINDING_FILENAME)
    if not isinstance(raw, dict):
        raise ExportError(f"{BINDING_FILENAME}: expected JSON object")
    required_top = {"version", "openbot_dir", "resources"}
    allowed_top = required_top | {"managed_skills"}
    raw_keys = set(raw.keys())
    if not required_top.issubset(raw_keys) or not raw_keys.issubset(allowed_top):
        raise ExportError(f"{BINDING_FILENAME}: unexpected top-level keys")

    version = raw["version"]
    if isinstance(version, bool) or version != BINDING_SCHEMA_VERSION:
        raise ExportError(f"{BINDING_FILENAME}: unsupported version {version!r}")

    stored_openbot_dir = raw["openbot_dir"]
    if not isinstance(stored_openbot_dir, str) or not stored_openbot_dir:
        raise ExportError(f"{BINDING_FILENAME}: invalid openbot_dir")
    expected_dir = _canonical_openbot_dir(openbot_dir)
    if stored_openbot_dir != expected_dir:
        raise ExportError(
            f"{BINDING_FILENAME} belongs to OpenBot directory {stored_openbot_dir!r}, "
            f"not {expected_dir!r}"
        )

    resources = raw["resources"]
    if not isinstance(resources, dict) or set(resources.keys()) != set(BINDING_RESOURCE_TYPES):
        raise ExportError(f"{BINDING_FILENAME}.resources: unexpected resource types")

    bindings: list[ResourceBinding] = []
    seen_remote_ids: dict[str, tuple[str, str]] = {}
    for resource_type in BINDING_RESOURCE_TYPES:
        entries = resources[resource_type]
        if not isinstance(entries, dict):
            raise ExportError(
                f"{BINDING_FILENAME}.resources.{resource_type}: expected JSON object"
            )
        folded_keys: dict[str, str] = {}
        for key, value in entries.items():
            if not isinstance(key, str) or not key:
                raise ExportError(
                    f"{BINDING_FILENAME}.resources.{resource_type}: key must be non-empty string"
                )
            if unicodedata.normalize("NFC", key) != key:
                raise ExportError(
                    f"{BINDING_FILENAME}.resources.{resource_type}: key must use NFC normalization: {key!r}"
                )
            folded = key.casefold()
            if folded in folded_keys:
                raise ExportError(
                    f"{BINDING_FILENAME}.resources.{resource_type}: case-fold colliding keys {key!r}"
                )
            folded_keys[folded] = key
            if not isinstance(value, dict) or set(value.keys()) != {"remote_id", "last_known_name"}:
                raise ExportError(
                    f"{BINDING_FILENAME}.resources.{resource_type}.{key}: unexpected entry schema"
                )
            remote_id = value["remote_id"]
            if not isinstance(remote_id, str) or not remote_id:
                raise ExportError(
                    f"{BINDING_FILENAME}.resources.{resource_type}.{key}: remote_id must be non-empty string"
                )
            last_known_name = value["last_known_name"]
            if not isinstance(last_known_name, str):
                raise ExportError(
                    f"{BINDING_FILENAME}.resources.{resource_type}.{key}: last_known_name must be string"
                )
            prev = seen_remote_ids.get(remote_id)
            if prev is not None:
                raise ExportError(
                    f"{BINDING_FILENAME}: duplicate remote_id {remote_id!r} bound to "
                    f"{prev[0]}/{prev[1]} and {resource_type}/{key}"
                )
            seen_remote_ids[remote_id] = (resource_type, key)
            bindings.append(
                ResourceBinding(
                    resource_type=resource_type,
                    key=key,
                    remote_id=remote_id,
                    last_known_name=unicodedata.normalize("NFC", last_known_name),
                )
            )

    managed_skills: dict[str, tuple[str, ...]] = {}
    if "managed_skills" in raw:
        raw_managed = raw["managed_skills"]
        if not isinstance(raw_managed, dict):
            raise ExportError(f"{BINDING_FILENAME}.managed_skills: expected JSON object")
        for agent_key, slugs in raw_managed.items():
            if not isinstance(agent_key, str) or not agent_key:
                raise ExportError(
                    f"{BINDING_FILENAME}.managed_skills: agent key must be non-empty string"
                )
            if unicodedata.normalize("NFC", agent_key) != agent_key:
                raise ExportError(
                    f"{BINDING_FILENAME}.managed_skills: agent key must use NFC normalization"
                )
            if not isinstance(slugs, list):
                raise ExportError(
                    f"{BINDING_FILENAME}.managed_skills.{agent_key}: expected JSON array"
                )
            normalized_slugs: list[str] = []
            seen_slugs: set[str] = set()
            for slug in slugs:
                if not isinstance(slug, str) or not slug:
                    raise ExportError(
                        f"{BINDING_FILENAME}.managed_skills.{agent_key}: skill slug must be non-empty string"
                    )
                if unicodedata.normalize("NFC", slug) != slug:
                    raise ExportError(
                        f"{BINDING_FILENAME}.managed_skills.{agent_key}: skill slug must use NFC normalization"
                    )
                if slug not in seen_slugs:
                    seen_slugs.add(slug)
                    normalized_slugs.append(slug)
            if normalized_slugs:
                managed_skills[agent_key] = tuple(sorted(normalized_slugs))

    return tuple(sorted(bindings, key=lambda b: (b.resource_type, b.key))), managed_skills


def load_bindings(config_dir: Path, openbot_dir: Path) -> tuple[ResourceBinding, ...]:
    bindings, _ = load_binding_state(config_dir, openbot_dir)
    return bindings


def render_bindings_bytes(
    openbot_dir: Path,
    bindings: Sequence[ResourceBinding],
    *,
    managed_skills: dict[str, Sequence[str]] | None = None,
) -> bytes:
    resources: dict[str, dict[str, dict[str, str]]] = {
        resource_type: {} for resource_type in BINDING_RESOURCE_TYPES
    }
    folded_by_type: dict[str, set[str]] = {
        resource_type: set() for resource_type in BINDING_RESOURCE_TYPES
    }
    seen_ids: set[str] = set()
    for binding in sorted(bindings, key=lambda b: (b.resource_type, b.key)):
        if binding.resource_type not in resources:
            raise ExportError(f"unsupported binding resource type: {binding.resource_type!r}")
        if not binding.key or unicodedata.normalize("NFC", binding.key) != binding.key:
            raise ExportError(f"invalid binding key: {binding.key!r}")
        if not binding.remote_id:
            raise ExportError(f"binding {binding.resource_type}/{binding.key} missing remote_id")
        folded = binding.key.casefold()
        if folded in folded_by_type[binding.resource_type] or binding.remote_id in seen_ids:
            raise ExportError(f"duplicate binding for {binding.resource_type}/{binding.key}")
        folded_by_type[binding.resource_type].add(folded)
        seen_ids.add(binding.remote_id)
        resources[binding.resource_type][binding.key] = {
            "remote_id": binding.remote_id,
            "last_known_name": unicodedata.normalize("NFC", binding.last_known_name),
        }
    payload: dict[str, object] = {
        "version": BINDING_SCHEMA_VERSION,
        "openbot_dir": _canonical_openbot_dir(openbot_dir),
        "resources": resources,
    }
    if managed_skills:
        normalized_managed = {
            agent_key: sorted({unicodedata.normalize("NFC", str(s)) for s in slugs if s})
            for agent_key, slugs in sorted(managed_skills.items())
            if slugs
        }
        if normalized_managed:
            payload["managed_skills"] = normalized_managed
    return (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _prepare_binding_destination(config_dir: Path) -> Path:
    cache_dir = config_dir / BINDING_CACHE_DIRNAME
    if cache_dir.exists() or cache_dir.is_symlink():
        if not is_regular_directory(cache_dir):
            raise ExportError(f"binding cache root is not a regular directory: {cache_dir}")
    else:
        cache_dir.mkdir(parents=True, exist_ok=True)
    target = cache_dir / BINDING_FILENAME
    if (target.exists() or target.is_symlink()) and not is_regular_file(target):
        raise ExportError(f"{BINDING_FILENAME}: expected regular file at {target}")
    return target


def stage_binding_write(
    config_dir: Path,
    openbot_dir: Path,
    bindings: Sequence[ResourceBinding],
    *,
    managed_skills: dict[str, Sequence[str]] | None = None,
) -> tuple[Path, Path]:
    target = _prepare_binding_destination(config_dir)
    payload = render_bindings_bytes(
        openbot_dir,
        bindings,
        managed_skills=managed_skills,
    )
    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(
            prefix=".bindings-",
            suffix=".tmp",
            dir=target.parent,
        )
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        tmp_path.chmod(stat.S_IRUSR | stat.S_IWUSR)
        return tmp_path, target
    except OSError as exc:
        if tmp_path is not None:
            discard_staged_binding(tmp_path)
        raise ExportError(f"could not stage {BINDING_FILENAME}: {exc}") from exc


def discard_staged_binding(tmp_path: Path) -> None:
    try:
        tmp_path.unlink(missing_ok=True)
    except OSError:
        pass


def commit_staged_binding(tmp_path: Path, target: Path) -> None:
    try:
        os.replace(tmp_path, target)
    except OSError as exc:
        raise ExportError(f"could not commit {BINDING_FILENAME}: {exc}") from exc


def write_bindings(
    config_dir: Path,
    openbot_dir: Path,
    bindings: Sequence[ResourceBinding],
    *,
    managed_skills: dict[str, Sequence[str]] | None = None,
) -> None:
    tmp_path, target = stage_binding_write(
        config_dir,
        openbot_dir,
        bindings,
        managed_skills=managed_skills,
    )
    try:
        commit_staged_binding(tmp_path, target)
    finally:
        discard_staged_binding(tmp_path)