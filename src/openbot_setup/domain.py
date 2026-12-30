from __future__ import annotations

import base64
import copy
import math
import os
import re
import unicodedata
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from .constants import (
    AGENT_MEMORY_API_KEY_MAX_LENGTH,
    AGENT_MEMORY_APPS,
    AGENT_MEMORY_APP_NAMES,
    AGENT_MEMORY_APP_SET,
    AGENT_MEMORY_APP_URLS,
    AGENT_MEMORY_BANK_ID_LIMIT,
    AGENT_MEMORY_URL_MAX_LENGTH,
    AGENT_SKILL_LIMIT_SET,
    CHANNEL_ASSIGNMENT_LIMIT_MAX,
    CHANNEL_ASSIGNMENT_LIMIT_MIN,
    CHANNEL_PARALLEL_LIMIT_MAX,
    CHANNEL_PARALLEL_LIMIT_MIN,
    CHANNEL_RETRY_RULE_SET,
    DEFAULT_CHANNEL_ASSIGNMENT_LIMIT,
    DEFAULT_CHANNEL_PARALLEL_LIMIT,
    DEFAULT_CHANNEL_RETRY_RULE,
    MAX_AGENT_KEY_LENGTH,
    MCP_ACCOUNT_FRAGMENT_PATTERN,
    ONE_TIME_ROUTINE_SCHEDULE_KIND,
    RESERVED_AGENT_IDS,
    WEBHOOK_EVENT_TYPE_MAX_LENGTH,
    WEBHOOK_FILTER_POINTER_MAX_LENGTH,
    WEBHOOK_SECRET_BYTES,
    WEBHOOK_SECRET_PREFIX,
)

_BEARER_TOKEN_PATTERN = re.compile(r"^bearer\s+(.+)$", re.IGNORECASE)
_HTTP_SCHEME_PREFIX_PATTERN = re.compile(r"^https?://", re.IGNORECASE)
_AGENT_MEMORY_ACCOUNT_UNSAFE = re.compile(r"[^A-Za-z0-9-]")
_INVALID_JSON_POINTER_TILDE = re.compile(r"~(?![01])")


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


def is_webhook_routine(routine: Any) -> bool:
    return isinstance(routine, dict) and isinstance(routine.get("webhook"), dict)


def is_managed_routine(schedule: Any, active: Any, webhook: Any = None) -> bool:
    if not bool(active):
        return False
    if webhook is not None:
        return isinstance(webhook, dict) and schedule is None
    return not is_one_time_schedule(schedule)


def is_valid_webhook_event_type(value: Any) -> bool:
    if value is None:
        return True
    return (
        isinstance(value, str)
        and bool(value.strip())
        and len(value) <= WEBHOOK_EVENT_TYPE_MAX_LENGTH
        and unicodedata.normalize("NFC", value) == value
    )


def is_valid_webhook_filter_pointer(value: Any) -> bool:
    if not isinstance(value, str) or len(value) > WEBHOOK_FILTER_POINTER_MAX_LENGTH:
        return False
    if value == "":
        return True
    return value.startswith("/") and _INVALID_JSON_POINTER_TILDE.search(value) is None


def is_valid_webhook_filter_value(value: Any) -> bool:
    if value is None or isinstance(value, (bool, str, int)):
        return True
    return isinstance(value, float) and math.isfinite(value)


def canonical_webhook_config(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {"eventType": None, "filters": []}
    raw_event_type = raw.get("eventType")
    event_type = (
        unicodedata.normalize("NFC", raw_event_type)
        if isinstance(raw_event_type, str)
        else None
    )
    raw_filters = raw.get("filters")
    filters: list[dict[str, Any]] = []
    if isinstance(raw_filters, list):
        for item in raw_filters:
            if not isinstance(item, dict):
                continue
            filters.append(
                {
                    "pointer": str(item.get("pointer", "")),
                    "value": copy.deepcopy(item.get("value")),
                }
            )
    return {
        "eventType": event_type,
        "filters": filters,
    }


def generate_webhook_secret() -> str:
    return f"{WEBHOOK_SECRET_PREFIX}{base64.b64encode(os.urandom(WEBHOOK_SECRET_BYTES)).decode('ascii')}"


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


def is_valid_channel_assignment_limit(value: Any) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and CHANNEL_ASSIGNMENT_LIMIT_MIN <= value <= CHANNEL_ASSIGNMENT_LIMIT_MAX
    )


def normalize_channel_assignment_limit(value: Any) -> int | None:
    if is_valid_channel_assignment_limit(value) and value != DEFAULT_CHANNEL_ASSIGNMENT_LIMIT:
        return value
    return None


def is_valid_agent_skill_limit(value: Any) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and value in AGENT_SKILL_LIMIT_SET
    )


def has_control_char(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def is_agent_memory_app_server_id(mcp_server_id: str) -> bool:
    return any(mcp_server_id.startswith(f"memory-{app}-") for app in AGENT_MEMORY_APPS)


def is_reserved_agent_memory_app_server_id(mcp_server_id: str) -> bool:
    return any(
        mcp_server_id == f"memory-{app}-{reserved_id}"
        for app in AGENT_MEMORY_APPS
        for reserved_id in RESERVED_AGENT_IDS
    )


def agent_memory_app_server_id(app: str, agent_id: str) -> str:
    return f"memory-{app}-{agent_id}"


def agent_memory_app_account_id(agent_id: str) -> str:
    safe = _AGENT_MEMORY_ACCOUNT_UNSAFE.sub("-", agent_id)[:48]
    return f"memory-{safe or 'agent'}"


def without_mcp_account_fragment(url: str) -> str:
    index = url.find("#")
    if index < 0:
        return url
    fragment = url[index:].strip()
    if MCP_ACCOUNT_FRAGMENT_PATTERN.match(fragment):
        return url[:index]
    return url


def mcp_account_url(url: str, account_id: str) -> str:
    fragment = f"#account-{account_id}"
    if not MCP_ACCOUNT_FRAGMENT_PATTERN.match(fragment):
        raise ValueError(f"invalid MCP account id: {account_id!r}")
    index = url.find("#")
    base = url if index < 0 else url[:index]
    return f"{base}{fragment}"


def is_valid_agent_memory_bank_id(value: Any) -> bool:
    return (
        isinstance(value, str)
        and 1 <= len(value) <= AGENT_MEMORY_BANK_ID_LIMIT
        and value == value.strip()
        and not has_control_char(value)
    )


def is_valid_memory_app_url(value: Any) -> bool:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > AGENT_MEMORY_URL_MAX_LENGTH
        or has_control_char(value)
        or "#" in value
        or any(ch.isspace() for ch in value)
        or not _HTTP_SCHEME_PREFIX_PATTERN.match(value)
    ):
        return False
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    if not parsed.hostname or "@" in parsed.netloc:
        return False
    if parsed.username is not None or parsed.password is not None or parsed.fragment:
        return False
    if port is not None and not (1 <= port <= 65535):
        return False
    return True


def is_valid_agent_memory_api_key(value: Any) -> bool:
    return (
        isinstance(value, str)
        and 1 <= len(value) <= AGENT_MEMORY_API_KEY_MAX_LENGTH
        and value == value.strip()
        and not has_control_char(value)
    )


def extract_memory_app_api_key(headers: Any) -> str | None:
    if not isinstance(headers, list):
        return None
    for item in headers:
        if not isinstance(item, dict):
            continue
        raw_key = item.get("key")
        raw_val = item.get("value")
        if not isinstance(raw_key, str) or not isinstance(raw_val, str):
            continue
        if raw_key.strip().lower() != "authorization":
            continue
        trimmed = raw_val.strip()
        if not trimmed or trimmed.lower() == "bearer":
            continue
        matched = _BEARER_TOKEN_PATTERN.match(trimmed)
        token = matched.group(1).strip() if matched is not None else trimmed
        if is_valid_agent_memory_api_key(token):
            return token
    return None


def canonical_agent_memory_source(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    app = raw.get("app")
    if not isinstance(app, str) or app not in AGENT_MEMORY_APP_SET:
        return None
    if app == "mem0":
        return {"app": "mem0"}
    default_url = AGENT_MEMORY_APP_URLS["hindsight"]
    raw_url = raw.get("url")
    url = raw_url if is_valid_memory_app_url(raw_url) else default_url
    raw_api_key = raw.get("apiKey")
    api_key = raw_api_key if is_valid_agent_memory_api_key(raw_api_key) else None
    raw_bank_id = raw.get("bankId")
    bank_id = raw_bank_id if is_valid_agent_memory_bank_id(raw_bank_id) else None
    self_hosted = (url != default_url) or (api_key is not None)
    out: dict[str, Any] = {"app": "hindsight"}
    if self_hosted:
        out["url"] = url
    if api_key is not None:
        out["apiKey"] = api_key
    if bank_id is not None:
        out["bankId"] = bank_id
    return out


def desired_agent_memory_source(prefs: Any) -> dict[str, Any] | None:
    if not isinstance(prefs, dict) or prefs.get("memory") is False:
        return None
    return canonical_agent_memory_source(prefs.get("memorySource"))


def extract_agent_memory_source_from_db(
    agent: dict[str, Any],
    memory_app_servers: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    if agent.get("memory") is False:
        return None
    raw_source = agent.get("memorySource")
    if not isinstance(raw_source, dict):
        return None
    app = raw_source.get("app")
    mcp_server_id = raw_source.get("mcpServerId")
    if (
        not isinstance(app, str)
        or app not in AGENT_MEMORY_APP_SET
        or not isinstance(mcp_server_id, str)
        or not mcp_server_id
    ):
        return None
    candidate: dict[str, Any] = {"app": app}
    if app == "hindsight":
        backing = memory_app_servers.get(mcp_server_id)
        if isinstance(backing, dict) and backing.get("transport") == "http":
            raw_url = backing.get("url")
            if isinstance(raw_url, str) and raw_url.strip():
                base_url = without_mcp_account_fragment(raw_url.strip())
                if is_valid_memory_app_url(base_url):
                    candidate["url"] = base_url
            api_key = extract_memory_app_api_key(backing.get("headers"))
            if api_key is not None:
                candidate["apiKey"] = api_key
        bank_id = raw_source.get("bankId")
        if is_valid_agent_memory_bank_id(bank_id):
            candidate["bankId"] = bank_id
    return canonical_agent_memory_source(candidate)


def agent_memory_source_record_for_db(
    memory_source: dict[str, Any],
    agent_id: str,
) -> dict[str, Any]:
    app = str(memory_source["app"])
    record: dict[str, Any] = {
        "app": app,
        "mcpServerId": agent_memory_app_server_id(app, agent_id),
    }
    if app == "hindsight":
        bank_id = memory_source.get("bankId")
        if is_valid_agent_memory_bank_id(bank_id):
            record["bankId"] = bank_id
    return record


def build_agent_memory_app_mcp_record(
    memory_source: dict[str, Any],
    agent_id: str,
) -> dict[str, Any]:
    app = str(memory_source["app"])
    server_id = agent_memory_app_server_id(app, agent_id)
    account_id = agent_memory_app_account_id(agent_id)
    raw_url = memory_source.get("url")
    base_url = raw_url if is_valid_memory_app_url(raw_url) else AGENT_MEMORY_APP_URLS[app]
    raw_api_key = memory_source.get("apiKey")
    headers = (
        [{"key": "Authorization", "value": f"Bearer {raw_api_key}"}]
        if app == "hindsight" and is_valid_agent_memory_api_key(raw_api_key)
        else []
    )
    return {
        "id": server_id,
        "name": f"{AGENT_MEMORY_APP_NAMES[app]} {account_id}",
        "transport": "http",
        "enabled": True,
        "command": "",
        "args": [],
        "env": [],
        "envPassthrough": [],
        "workingDirectory": "",
        "url": mcp_account_url(base_url, account_id),
        "headers": headers,
    }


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
class WebhookRoutineBinding:
    owner_kind: str
    key: str
    owner_id: str
    routine_id: str
    route_id: str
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
    webhook_routine_bindings: tuple[WebhookRoutineBinding, ...] = ()
    agent_webhook_routine_ids: tuple[tuple[str, str], ...] = ()
    channel_webhook_routine_ids: tuple[tuple[str, str], ...] = ()