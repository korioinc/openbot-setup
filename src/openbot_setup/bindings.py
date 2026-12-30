from __future__ import annotations

import json
import os
import stat
import tempfile
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from .constants import (
    BINDING_CACHE_DIRNAME,
    BINDING_FILENAME,
    BINDING_RESOURCE_TYPES,
    BINDING_SCHEMA_VERSION,
    WEBHOOK_ROUTINE_OWNER_KINDS,
)
from .domain import ResourceBinding, WebhookRoutineBinding
from .errors import ExportError
from .filesystem import is_regular_directory, is_regular_file, read_json_file


@dataclass(frozen=True)
class BindingCache:
    bindings: tuple[ResourceBinding, ...] = ()
    managed_skills: dict[str, tuple[str, ...]] = field(default_factory=dict)
    webhook_routines: tuple[WebhookRoutineBinding, ...] = ()


def binding_path(config_dir: Path) -> Path:
    return config_dir / BINDING_CACHE_DIRNAME / BINDING_FILENAME


def _canonical_openbot_dir(openbot_dir: Path) -> str:
    return openbot_dir.expanduser().resolve().as_posix()


def load_binding_cache(
    config_dir: Path,
    openbot_dir: Path,
) -> BindingCache:
    cache_dir = config_dir / BINDING_CACHE_DIRNAME
    if cache_dir.exists() or cache_dir.is_symlink():
        if not is_regular_directory(cache_dir):
            raise ExportError(f"binding cache root is not a regular directory: {cache_dir}")
    else:
        return BindingCache()

    path = cache_dir / BINDING_FILENAME
    if not path.exists() and not path.is_symlink():
        return BindingCache()

    raw = read_json_file(path, BINDING_FILENAME)
    if not isinstance(raw, dict):
        raise ExportError(f"{BINDING_FILENAME}: expected JSON object")
    required_top = {"version", "openbot_dir", "resources"}
    allowed_top = required_top | {"managed_skills", "webhook_routines"}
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

    webhook_routines: list[WebhookRoutineBinding] = []
    if "webhook_routines" in raw:
        raw_webhooks = raw["webhook_routines"]
        if not isinstance(raw_webhooks, dict):
            raise ExportError(f"{BINDING_FILENAME}.webhook_routines: expected JSON object")
        unexpected_owner_kinds = set(raw_webhooks.keys()) - set(WEBHOOK_ROUTINE_OWNER_KINDS)
        if unexpected_owner_kinds:
            raise ExportError(
                f"{BINDING_FILENAME}.webhook_routines: unexpected owner kinds"
            )
        seen_routine_ids: dict[tuple[str, str], str] = {}
        seen_route_ids: dict[str, tuple[str, str]] = {}
        for owner_kind in WEBHOOK_ROUTINE_OWNER_KINDS:
            if owner_kind not in raw_webhooks:
                continue
            entries = raw_webhooks[owner_kind]
            if not isinstance(entries, dict):
                raise ExportError(
                    f"{BINDING_FILENAME}.webhook_routines.{owner_kind}: expected JSON object"
                )
            folded_keys: dict[str, str] = {}
            for key, value in entries.items():
                if not isinstance(key, str) or not key:
                    raise ExportError(
                        f"{BINDING_FILENAME}.webhook_routines.{owner_kind}: key must be non-empty string"
                    )
                if unicodedata.normalize("NFC", key) != key:
                    raise ExportError(
                        f"{BINDING_FILENAME}.webhook_routines.{owner_kind}: key must use NFC normalization: {key!r}"
                    )
                folded = key.casefold()
                if folded in folded_keys:
                    raise ExportError(
                        f"{BINDING_FILENAME}.webhook_routines.{owner_kind}: case-fold colliding keys {key!r}"
                    )
                folded_keys[folded] = key
                if not isinstance(value, dict) or set(value.keys()) != {
                    "owner_id",
                    "routine_id",
                    "route_id",
                    "last_known_name",
                }:
                    raise ExportError(
                        f"{BINDING_FILENAME}.webhook_routines.{owner_kind}.{key}: unexpected entry schema"
                    )
                owner_id = value["owner_id"]
                routine_id = value["routine_id"]
                route_id = value["route_id"]
                last_known_name = value["last_known_name"]
                if not isinstance(owner_id, str) or not owner_id:
                    raise ExportError(
                        f"{BINDING_FILENAME}.webhook_routines.{owner_kind}.{key}: owner_id must be non-empty string"
                    )
                if not isinstance(routine_id, str) or not routine_id:
                    raise ExportError(
                        f"{BINDING_FILENAME}.webhook_routines.{owner_kind}.{key}: routine_id must be non-empty string"
                    )
                if not isinstance(route_id, str) or not route_id:
                    raise ExportError(
                        f"{BINDING_FILENAME}.webhook_routines.{owner_kind}.{key}: route_id must be non-empty string"
                    )
                if not isinstance(last_known_name, str):
                    raise ExportError(
                        f"{BINDING_FILENAME}.webhook_routines.{owner_kind}.{key}: last_known_name must be string"
                    )
                routine_key_pair = (owner_kind, routine_id)
                prev_key = seen_routine_ids.get(routine_key_pair)
                if prev_key is not None:
                    raise ExportError(
                        f"{BINDING_FILENAME}: duplicate webhook routine_id {routine_id!r} bound to "
                        f"{owner_kind}/{prev_key} and {owner_kind}/{key}"
                    )
                seen_routine_ids[routine_key_pair] = key
                prev_route = seen_route_ids.get(route_id)
                if prev_route is not None:
                    raise ExportError(
                        f"{BINDING_FILENAME}: duplicate webhook route_id {route_id!r} bound to "
                        f"{prev_route[0]}/{prev_route[1]} and {owner_kind}/{key}"
                    )
                seen_route_ids[route_id] = (owner_kind, key)
                webhook_routines.append(
                    WebhookRoutineBinding(
                        owner_kind=owner_kind,
                        key=key,
                        owner_id=owner_id,
                        routine_id=routine_id,
                        route_id=route_id,
                        last_known_name=unicodedata.normalize("NFC", last_known_name),
                    )
                )

    return BindingCache(
        bindings=tuple(sorted(bindings, key=lambda b: (b.resource_type, b.key))),
        managed_skills=managed_skills,
        webhook_routines=tuple(sorted(webhook_routines, key=lambda b: (b.owner_kind, b.key))),
    )


def load_binding_state(
    config_dir: Path,
    openbot_dir: Path,
) -> tuple[tuple[ResourceBinding, ...], dict[str, tuple[str, ...]]]:
    cache = load_binding_cache(config_dir, openbot_dir)
    return cache.bindings, cache.managed_skills


def load_bindings(config_dir: Path, openbot_dir: Path) -> tuple[ResourceBinding, ...]:
    return load_binding_cache(config_dir, openbot_dir).bindings


def render_bindings_bytes(
    openbot_dir: Path,
    bindings: Sequence[ResourceBinding],
    *,
    managed_skills: dict[str, Sequence[str]] | None = None,
    webhook_routines: Sequence[WebhookRoutineBinding] = (),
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
    if webhook_routines:
        webhook_payload: dict[str, dict[str, dict[str, str]]] = {
            owner_kind: {} for owner_kind in WEBHOOK_ROUTINE_OWNER_KINDS
        }
        folded_by_owner: dict[str, set[str]] = {
            owner_kind: set() for owner_kind in WEBHOOK_ROUTINE_OWNER_KINDS
        }
        seen_wh_routine_ids: set[tuple[str, str]] = set()
        seen_wh_route_ids: set[str] = set()
        for wb in sorted(webhook_routines, key=lambda item: (item.owner_kind, item.key)):
            if wb.owner_kind not in webhook_payload:
                raise ExportError(f"unsupported webhook binding owner kind: {wb.owner_kind!r}")
            if not wb.key or unicodedata.normalize("NFC", wb.key) != wb.key:
                raise ExportError(f"invalid webhook binding key: {wb.key!r}")
            if not wb.owner_id:
                raise ExportError(f"webhook binding {wb.owner_kind}/{wb.key} missing owner_id")
            if not wb.routine_id:
                raise ExportError(f"webhook binding {wb.owner_kind}/{wb.key} missing routine_id")
            if not wb.route_id:
                raise ExportError(f"webhook binding {wb.owner_kind}/{wb.key} missing route_id")
            folded = wb.key.casefold()
            routine_pair = (wb.owner_kind, wb.routine_id)
            if (
                folded in folded_by_owner[wb.owner_kind]
                or routine_pair in seen_wh_routine_ids
                or wb.route_id in seen_wh_route_ids
            ):
                raise ExportError(f"duplicate webhook binding for {wb.owner_kind}/{wb.key}")
            folded_by_owner[wb.owner_kind].add(folded)
            seen_wh_routine_ids.add(routine_pair)
            seen_wh_route_ids.add(wb.route_id)
            webhook_payload[wb.owner_kind][wb.key] = {
                "owner_id": wb.owner_id,
                "routine_id": wb.routine_id,
                "route_id": wb.route_id,
                "last_known_name": unicodedata.normalize("NFC", wb.last_known_name),
            }
        payload["webhook_routines"] = webhook_payload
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
    webhook_routines: Sequence[WebhookRoutineBinding] = (),
) -> tuple[Path, Path]:
    target = _prepare_binding_destination(config_dir)
    payload = render_bindings_bytes(
        openbot_dir,
        bindings,
        managed_skills=managed_skills,
        webhook_routines=webhook_routines,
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
    webhook_routines: Sequence[WebhookRoutineBinding] = (),
) -> None:
    tmp_path, target = stage_binding_write(
        config_dir,
        openbot_dir,
        bindings,
        managed_skills=managed_skills,
        webhook_routines=webhook_routines,
    )
    try:
        commit_staged_binding(tmp_path, target)
    finally:
        discard_staged_binding(tmp_path)