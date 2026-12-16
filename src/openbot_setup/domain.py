from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from typing import Any

from .constants import MAX_AGENT_KEY_LENGTH, ONE_TIME_ROUTINE_SCHEDULE_KIND


def is_valid_agent_key(key: str) -> bool:
    return (
        bool(key)
        and len(key) <= MAX_AGENT_KEY_LENGTH
        and unicodedata.normalize("NFC", key) == key
        and key == key.lower()
        and not key.startswith("-")
        and not key.endswith("-")
        and "--" not in key
        and all(ch.isalnum() or ch == "-" for ch in key)
    )


def is_one_time_schedule(schedule: Any) -> bool:
    return isinstance(schedule, dict) and schedule.get("kind") == ONE_TIME_ROUTINE_SCHEDULE_KIND


@dataclass(frozen=True)
class ResourceBinding:
    resource_type: str
    key: str
    remote_id: str
    last_known_name: str


@dataclass(frozen=True)
class ResourceMatch:
    resource_type: str
    key: str
    remote_id: str


@dataclass(frozen=True)
class FieldChange:
    field: str
    before: Any
    after: Any
    sensitive: bool = False


@dataclass(frozen=True)
class Operation:
    phase: int
    action: str
    resource_type: str
    key: str
    name: str
    remote_id: str | None
    changes: tuple[FieldChange, ...] = ()
    desired: Any | None = None
    destructive: bool = False


@dataclass(frozen=True)
class DesiredState:
    agents: tuple[dict[str, Any], ...]
    channels: tuple[dict[str, Any], ...]
    mcp: tuple[dict[str, Any], ...]
    workflows: tuple[dict[str, Any], ...]
    settings: dict[str, Any]
    server: dict[str, Any]
    vault: dict[str, Any]
    fingerprint: str
    shared_skill_paths: tuple[tuple[str, str], ...] = ()
    managed_skill_digests: tuple[tuple[str, str], ...] = ()
    agent_instructions: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Plan:
    openbot_dir: str
    local_fingerprint: str
    remote_fingerprint: str
    bindings: tuple[ResourceBinding, ...]
    matches: tuple[ResourceMatch, ...]
    operations: tuple[Operation, ...]
    agent_ids: tuple[tuple[str, str], ...]
    channel_ids: tuple[tuple[str, str], ...]
    mcp_ids: tuple[tuple[str, str], ...]
    workflow_ids: tuple[tuple[str, str], ...]
    managed_skills: tuple[tuple[str, tuple[str, ...]], ...] = ()