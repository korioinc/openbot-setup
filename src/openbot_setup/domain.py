from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from typing import Any

from .constants import (
    CHANNEL_PARALLEL_LIMIT_MAX,
    CHANNEL_PARALLEL_LIMIT_MIN,
    CHANNEL_RETRY_RULE_SET,
    DEFAULT_CHANNEL_PARALLEL_LIMIT,
    DEFAULT_CHANNEL_RETRY_RULE,
    MAX_AGENT_KEY_LENGTH,
    ONE_TIME_ROUTINE_SCHEDULE_KIND,
)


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


def is_valid_channel_retry_rule(value: Any) -> bool:
    return isinstance(value, str) and value in CHANNEL_RETRY_RULE_SET


def normalize_channel_retry_rule(value: Any) -> str | None:
    if is_valid_channel_retry_rule(value) and value != DEFAULT_CHANNEL_RETRY_RULE:
        return value
    return None


def is_valid_channel_parallel_limit(value: Any) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and CHANNEL_PARALLEL_LIMIT_MIN <= value <= CHANNEL_PARALLEL_LIMIT_MAX
    )


def normalize_channel_parallel_limit(value: Any) -> int | None:
    if is_valid_channel_parallel_limit(value) and value != DEFAULT_CHANNEL_PARALLEL_LIMIT:
        return value
    return None


def _valid_runtime_override(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    provider = value.get("provider")
    model = value.get("model")
    if not isinstance(provider, str) or not provider.strip():
        return None
    if not isinstance(model, str) or not model.strip():
        return None
    return value


def active_agent_runtime_override(agent: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    for key in ("pendingRuntime", "usageLimitReturn"):
        override = _valid_runtime_override(agent.get(key))
        if override is not None:
            return key, override
    return None


def resolve_agent_runtime_defaults(agent: dict[str, Any]) -> dict[str, Any]:
    active = active_agent_runtime_override(agent)
    if active is None:
        return dict(agent)
    source, override = active
    resolved = dict(agent)
    current_provider = agent.get("provider")
    target_provider = override["provider"]
    resolved["provider"] = target_provider
    resolved["model"] = override["model"]
    effort = override.get("reasoningEffort")
    if isinstance(effort, str) and effort.strip():
        resolved["reasoningEffort"] = effort
    if source == "usageLimitReturn":
        override_fast = override.get("fastMode")
        if override_fast is True:
            resolved["fastMode"] = True
            if override.get("ultrafast") is True:
                resolved["ultrafast"] = True
            else:
                resolved.pop("ultrafast", None)
        elif override_fast is False:
            resolved["fastMode"] = False
            resolved.pop("ultrafast", None)
        elif target_provider != current_provider and resolved.get("fastMode") is True:
            resolved["fastMode"] = False
            resolved.pop("ultrafast", None)
        elif not resolved.get("fastMode"):
            resolved.pop("ultrafast", None)
    else:
        if target_provider != current_provider and resolved.get("fastMode") is True:
            resolved["fastMode"] = False
            resolved.pop("ultrafast", None)
        elif not resolved.get("fastMode"):
            resolved.pop("ultrafast", None)
    account = override.get("providerAccountId")
    if isinstance(account, str) and account.strip():
        resolved["providerAccountId"] = account
    else:
        resolved.pop("providerAccountId", None)
    return resolved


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