from __future__ import annotations

import copy
import hashlib
import json
import unicodedata
from pathlib import Path
from typing import Any

from .constants import (
    AGENTS_DIRNAME,
    AGENT_INSTRUCTIONS_FILENAME,
    AGENT_MEMORY_API_KEY_MAX_LENGTH,
    AGENT_MEMORY_APPS,
    AGENT_MEMORY_APP_SET,
    AGENT_MEMORY_APP_URLS,
    AGENT_MEMORY_BANK_ID_LIMIT,
    AGENT_MEMORY_SELF_HOSTED_APPS,
    AGENT_MEMORY_SOURCE_ALLOWED_KEYS,
    AGENT_MEMORY_URL_MAX_LENGTH,
    AGENT_METADATA_FILENAME,
    AGENT_SKILL_LIMITS,
    API_KEY_NAME_PATTERN,
    CHANNEL_ASSIGNMENT_LIMIT_MAX,
    CHANNEL_ASSIGNMENT_LIMIT_MIN,
    CHANNEL_PARALLEL_LIMIT_MAX,
    CHANNEL_PARALLEL_LIMIT_MIN,
    CHANNEL_RETRY_RULES,
    CONTEXT_COMPACTION_SIZE_MAX_TOKENS,
    CONTEXT_COMPACTION_SIZE_MIN_TOKENS,
    CONTEXT_COMPACTION_SIZE_PROVIDER_SET,
    DEFAULT_CONTEXT_COMPACTION_SIZE,
    DEFAULT_SERVER_PREFERENCES,
    LEGACY_AGENTS_FILENAME,
    MANAGED_EXPORT_FILES,
    MAX_AGENT_INSTRUCTIONS_CHARS,
    MAX_CHANNELS,
    MAX_WORKFLOWS,
    ONE_TIME_ROUTINE_SCHEDULE_KIND,
    RESERVED_MCP_SERVER_NAMES,
    SIDEBAR_MAX_FOLDER_DEPTH,
    SIDEBAR_PIN_LIMIT,
    SIDEBAR_SECTIONS_LIMIT,
    SIDEBAR_SECTION_NAME_LIMIT,
    WEBHOOK_ALLOWED_KEYS,
    WEBHOOK_EVENT_TYPE_MAX_LENGTH,
    WEBHOOK_FILTER_ALLOWED_KEYS,
    WEBHOOK_FILTER_POINTER_MAX_LENGTH,
    WEBHOOK_MAX_FILTERS,
    WEBHOOK_MAX_ROUTES,
)
from .domain import (
    DesiredState,
    canonical_webhook_config,
    desired_agent_memory_source,
    is_valid_agent_key,
    is_valid_agent_memory_api_key,
    is_valid_agent_memory_bank_id,
    is_valid_agent_skill_limit,
    is_valid_channel_assignment_limit,
    is_valid_channel_parallel_limit,
    is_valid_channel_retry_rule,
    is_valid_memory_app_url,
    is_valid_webhook_event_type,
    is_valid_webhook_filter_pointer,
    is_valid_webhook_filter_value,
    is_webhook_routine,
    normalize_channel_assignment_limit,
    normalize_channel_parallel_limit,
    normalize_channel_retry_rule,
)
from .errors import ExportError, PlanError, raise_if_errors
from .filesystem import is_regular_directory, is_regular_file, read_utf8_text
from .skill_ignore import SkillIgnoreMatcher
from .skills import (
    index_shared_skills,
    skill_manifest_digest,
    skill_tree_manifest,
)


def _read_plan_json(path: Path, label: str, errors: list[str]) -> tuple[bool, Any]:
    if not is_regular_file(path):
        errors.append(f"{label}: expected regular file at {path}")
        return False, None
    try:
        text = read_utf8_text(path, label)
    except ExportError as exc:
        errors.extend(exc.errors)
        return False, None
    try:
        return True, json.loads(text)
    except json.JSONDecodeError:
        errors.append(f"{label}: invalid JSON at {path}")
        return False, None


def _check_dict(value: Any, label: str, errors: list[str]) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        errors.append(f"{label}: expected JSON object")
        return None
    return value


def _check_list(value: Any, label: str, errors: list[str]) -> list[Any] | None:
    if not isinstance(value, list):
        errors.append(f"{label}: expected JSON array")
        return None
    return value


def _check_str(value: Any, label: str, errors: list[str]) -> str | None:
    if not isinstance(value, str):
        errors.append(f"{label}: expected string")
        return None
    return value


def _check_nonempty_nfc_str(value: Any, label: str, errors: list[str]) -> str | None:
    text = _check_str(value, label, errors)
    if text is None:
        return None
    if not text or not text.strip():
        errors.append(f"{label}: expected non-empty string")
        return None
    if unicodedata.normalize("NFC", text) != text:
        errors.append(f"{label}: expected NFC-normalized string")
        return None
    return text


def _check_bool(value: Any, label: str, errors: list[str]) -> bool | None:
    if not isinstance(value, bool):
        errors.append(f"{label}: expected boolean")
        return None
    return value


def _check_number(value: Any, label: str, errors: list[str]) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        errors.append(f"{label}: expected number")
        return None
    return float(value)


def _check_context_compaction_tokens(
    value: Any,
    label: str,
    errors: list[str],
) -> tuple[bool, int | None]:
    if value is None:
        return True, None
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < CONTEXT_COMPACTION_SIZE_MIN_TOKENS
        or value > CONTEXT_COMPACTION_SIZE_MAX_TOKENS
    ):
        errors.append(
            f"{label}: expected null or integer between "
            f"{CONTEXT_COMPACTION_SIZE_MIN_TOKENS} and {CONTEXT_COMPACTION_SIZE_MAX_TOKENS}"
        )
        return False, None
    return True, value


def normalize_routine(routine: dict[str, Any], *, is_agent: bool) -> dict[str, Any]:
    normalized: dict[str, Any] = {
        "key": str(routine["key"]),
        "name": unicodedata.normalize("NFC", str(routine.get("name", ""))),
        "instruction": str(routine.get("instruction", "")),
        "active": bool(routine.get("active", True)),
        "timezone": str(routine.get("timezone", "UTC")),
    }
    if is_webhook_routine(routine):
        normalized["webhook"] = canonical_webhook_config(routine["webhook"])
    else:
        normalized["schedule"] = copy.deepcopy(routine.get("schedule", {}))
    normalized["limitPolicy"] = str(routine.get("limitPolicy", "wait"))
    normalized["missedPolicy"] = str(routine.get("missedPolicy", "skip"))
    if is_agent:
        normalized["runIn"] = str(routine.get("runIn", "chat"))
    return normalized


def normalize_agent_for_plan(
    agent: dict[str, Any],
    *,
    managed_skill_digests: dict[str, str] | None = None,
    instructions: str | None = None,
) -> dict[str, Any]:
    raw_prefs = agent.get("preferences")
    prefs = raw_prefs if isinstance(raw_prefs, dict) else {}
    normalized_prefs: dict[str, Any] = {}
    for opt_key in (
        "access",
        "computerUse",
        "allowAutomation",
        "allowNewChat",
        "quickAcknowledgement",
        "fastMode",
        "backupModels",
        "notificationLevel",
    ):
        val = prefs.get(opt_key)
        if opt_key == "access":
            if val:
                normalized_prefs[opt_key] = val
        elif val is not None:
            normalized_prefs[opt_key] = copy.deepcopy(val)
    if prefs.get("memory") is False:
        normalized_prefs["memory"] = False
    else:
        memory_source = desired_agent_memory_source(prefs)
        if memory_source is not None:
            normalized_prefs["memorySource"] = memory_source
    if prefs.get("ultrafast"):
        normalized_prefs["ultrafast"] = True
    if prefs.get("hidden"):
        normalized_prefs["hidden"] = True
        normalized_prefs["hiddenWorks"] = True
    if prefs.get("pinned"):
        normalized_prefs["pinned"] = True
    normalized_prefs["autoApprove"] = bool(prefs.get("autoApprove", True))
    raw_api_key_names = prefs.get("apiKeyNames")
    if isinstance(raw_api_key_names, list):
        api_key_names = sorted({str(name) for name in raw_api_key_names if isinstance(name, str)})
        if api_key_names:
            normalized_prefs["apiKeyNames"] = api_key_names

    routines = sorted(
        (
            normalize_routine(r, is_agent=True)
            for r in agent.get("routines", [])
            if isinstance(r, dict)
        ),
        key=lambda r: r["key"],
    )

    normalized: dict[str, Any] = {
        "name": unicodedata.normalize("NFC", str(agent.get("name", ""))),
        "title": str(agent.get("title", "")),
        "description": str(agent.get("description", "")),
        "avatarSeed": str(agent.get("avatarSeed", "")),
        "avatarHue": agent.get("avatarHue"),
    }
    for truthy_key in (
        "avatarColor",
        "chatColor",
        "liveVoice",
        "spokenVoice",
        "busyMessageMode",
    ):
        if agent.get(truthy_key):
            normalized[truthy_key] = agent[truthy_key]
    normalized["provider"] = agent.get("provider")
    normalized["model"] = agent.get("model")
    normalized["reasoningEffort"] = agent.get("reasoningEffort")
    normalized["notifications"] = bool(agent.get("notifications", True))
    if "taskLimit" in agent and agent["taskLimit"] is not None:
        normalized["taskLimit"] = agent["taskLimit"]
    if managed_skill_digests:
        normalized["skills"] = dict(sorted(managed_skill_digests.items()))
    normalized["mcpServers"] = sorted(
        {
            unicodedata.normalize("NFC", str(name))
            for name in agent.get("mcpServers", [])
            if isinstance(name, str) and name
        }
    )
    if instructions:
        normalized["instructions"] = instructions
    normalized["routines"] = routines
    normalized["preferences"] = normalized_prefs
    return normalized


def normalize_channel_for_plan(channel: dict[str, Any]) -> dict[str, Any]:
    routines = sorted(
        (
            normalize_routine(r, is_agent=False)
            for r in channel.get("routines", [])
            if isinstance(r, dict)
        ),
        key=lambda r: r["key"],
    )
    normalized: dict[str, Any] = {
        "name": unicodedata.normalize("NFC", str(channel.get("name", ""))),
        "title": str(channel.get("title", "")),
        "instructions": str(channel.get("instructions", "")),
        "members": list(channel.get("members", [])),
        "lead": channel.get("lead"),
        "archived": bool(channel.get("archived", False)),
        "routines": routines,
    }
    if "isolated" in channel and channel["isolated"] is not None:
        normalized["isolated"] = channel["isolated"]
    if channel.get("icon"):
        normalized["icon"] = channel["icon"]
    retry_rule = normalize_channel_retry_rule(channel.get("retryRule"))
    if retry_rule is not None:
        normalized["retryRule"] = retry_rule
    parallel_limit = normalize_channel_parallel_limit(channel.get("parallelLimit"))
    if parallel_limit is not None:
        normalized["parallelLimit"] = parallel_limit
    assignment_limit = normalize_channel_assignment_limit(channel.get("assignmentLimit"))
    if assignment_limit is not None:
        normalized["assignmentLimit"] = assignment_limit
    if channel.get("pinned"):
        normalized["pinned"] = True
    return normalized


def normalize_mcp_for_plan(server: dict[str, Any], position: int) -> dict[str, Any]:
    return {
        "name": unicodedata.normalize("NFC", str(server.get("name", ""))),
        "transport": str(server.get("transport", "stdio")),
        "enabled": bool(server.get("enabled", True)),
        "command": str(server.get("command", "")),
        "args": [str(item) for item in server.get("args", [])],
        "env": copy.deepcopy(list(server.get("env", []))),
        "envPassthrough": [str(item) for item in server.get("envPassthrough", [])],
        "workingDirectory": str(server.get("workingDirectory", "")),
        "url": str(server.get("url", "")),
        "headers": copy.deepcopy(list(server.get("headers", []))),
        "allowAllAgents": bool(server.get("allowAllAgents", False)),
        "position": position,
    }


def _normalize_workflow_node(node: dict[str, Any]) -> dict[str, Any]:
    at = node.get("at", {})
    normalized: dict[str, Any] = {
        "id": str(node["id"]),
        "kind": str(node["kind"]),
        "at": {
            "x": float(at.get("x", 0.0)),
            "y": float(at.get("y", 0.0)),
        },
    }
    raw_size = node.get("size")
    if isinstance(raw_size, dict) and raw_size:
        ordered_keys = [
            k for k in ("width", "height", "font") if k in raw_size and raw_size[k] is not None
        ]
        ordered_keys.extend(
            sorted(
                str(k)
                for k, v in raw_size.items()
                if v is not None and k not in {"width", "height", "font"}
            )
        )
        size = {k: float(raw_size[k]) for k in ordered_keys}
        if size:
            normalized["size"] = size
    if node.get("locked"):
        normalized["locked"] = True
    normalized["fields"] = copy.deepcopy(node.get("fields", {}))
    if node.get("schedule") is not None:
        normalized["schedule"] = copy.deepcopy(node["schedule"])
    return normalized


def _normalize_workflow_edge(edge: dict[str, Any]) -> dict[str, Any]:
    normalized: dict[str, Any] = {
        "id": str(edge["id"]),
        "from": str(edge["from"]),
        "to": str(edge["to"]),
        "type": str(edge["type"]),
    }
    if edge.get("branch") is not None:
        normalized["branch"] = str(edge["branch"])
    return normalized


def normalize_workflow_for_plan(workflow: dict[str, Any]) -> dict[str, Any]:
    graph = workflow.get("graph", {})
    return {
        "title": unicodedata.normalize("NFC", str(workflow.get("title", ""))),
        "format": int(workflow.get("format", 1)),
        "graph": {
            "nodes": [
                _normalize_workflow_node(node)
                for node in graph.get("nodes", [])
                if isinstance(node, dict)
            ],
            "edges": [
                _normalize_workflow_edge(edge)
                for edge in graph.get("edges", [])
                if isinstance(edge, dict)
            ],
            "strokes": copy.deepcopy(list(graph.get("strokes", []))),
        },
    }


def normalize_custom_provider(provider: dict[str, Any]) -> dict[str, Any]:
    headers = copy.deepcopy(list(provider.get("headers") or []))
    api_key = provider.get("apiKey")
    if not api_key and not headers:
        api_key = None
    needs_api_key = bool(api_key) or bool(headers)
    normalized: dict[str, Any] = {
        "id": str(provider["id"]),
        "name": str(provider.get("name", "")),
        "baseUrl": str(provider.get("baseUrl", "")),
        "apiKey": api_key,
        "models": copy.deepcopy(list(provider.get("models", []))),
        "headers": headers,
        "needsApiKey": needs_api_key,
    }
    harness = provider.get("harness")
    if isinstance(harness, str) and harness and harness != "opencode":
        normalized["harness"] = harness
    return normalized


def normalize_custom_agent(agent: dict[str, Any]) -> dict[str, Any]:
    raw_env = agent.get("env") or {}
    return {
        "id": str(agent["id"]),
        "name": str(agent.get("name", "")),
        "command": str(agent.get("command", "")),
        "args": [str(item) for item in agent.get("args", [])],
        "envNames": [str(item) for item in agent.get("envNames", [])],
        "env": {str(k): str(v) for k, v in sorted(raw_env.items())},
    }


def _normalize_sidebar_section(section: dict[str, Any]) -> dict[str, Any]:
    normalized: dict[str, Any] = {
        "name": unicodedata.normalize("NFC", str(section["name"])),
    }
    parent = section.get("parent")
    if isinstance(parent, str) and parent:
        normalized["parent"] = unicodedata.normalize("NFC", parent)
    normalized["agentKeys"] = sorted({str(k) for k in section.get("agentKeys", [])})
    normalized["channelKeys"] = sorted({str(k) for k in section.get("channelKeys", [])})
    return normalized


def normalize_settings_for_plan(settings: dict[str, Any]) -> dict[str, Any]:
    providers = [
        normalize_custom_provider(p)
        for p in settings.get("customProviders", [])
        if isinstance(p, dict)
    ]
    agents = [
        normalize_custom_agent(a)
        for a in settings.get("customAgents", [])
        if isinstance(a, dict)
    ]
    sections = sorted(
        (
            _normalize_sidebar_section(section)
            for section in settings.get("sidebarSections", [])
            if isinstance(section, dict)
        ),
        key=lambda section: str(section["name"]),
    )
    flows = sorted(
        (
            {
                "routineKey": str(flow["routineKey"]),
                "fromAgentKey": str(flow["fromAgentKey"]),
                "toAgentKey": str(flow["toAgentKey"]),
                "instruction": str(flow.get("instruction", "")),
            }
            for flow in settings.get("routineFlows", [])
            if isinstance(flow, dict)
        ),
        key=lambda f: (f["routineKey"], f["fromAgentKey"], f["toAgentKey"]),
    )
    positions = sorted(
        (
            {
                "agentKey": str(pos["agentKey"]),
                "nodeKey": str(pos["nodeKey"]),
                "x": float(pos["x"]),
                "y": float(pos["y"]),
            }
            for pos in settings.get("routineFlowPositions", [])
            if isinstance(pos, dict)
        ),
        key=lambda p: (p["agentKey"], p["nodeKey"]),
    )
    return {
        "customProviders": providers,
        "customAgents": agents,
        "sidebarSections": sections,
        "routineFlows": flows,
        "routineFlowPositions": positions,
    }


def normalize_server_for_plan(server: dict[str, Any]) -> dict[str, Any]:
    errors: list[str] = []
    merged = copy.deepcopy(DEFAULT_SERVER_PREFERENCES)
    has_legacy_claude = "claudeCompactWindow" in server
    explicit_claude_in_sizes = False
    compaction_by_provider: dict[str, int | None] = {}
    for key, value in sorted(server.items()):
        if key not in DEFAULT_SERVER_PREFERENCES and key != "claudeCompactWindow":
            errors.append(f"server.json: unknown preference key {key!r}")
            continue
        if key == "claudeCompactWindow":
            continue
        if key == "modelVisibility":
            if not isinstance(value, list):
                errors.append("server.json.modelVisibility: expected JSON array")
                continue
            entries: list[dict[str, Any]] = []
            for item in value:
                entry = _check_dict(item, "server.json.modelVisibility[]", errors)
                if entry is None:
                    continue
                provider = _check_nonempty_nfc_str(
                    entry.get("provider"),
                    "server.json.modelVisibility[].provider",
                    errors,
                )
                raw_hidden = _check_list(
                    entry.get("hidden"),
                    "server.json.modelVisibility[].hidden",
                    errors,
                )
                hidden_items: list[str] = []
                if raw_hidden is not None:
                    for model_id in raw_hidden:
                        model_str = _check_str(
                            model_id,
                            "server.json.modelVisibility[].hidden[]",
                            errors,
                        )
                        if model_str is not None:
                            hidden_items.append(model_str)
                hidden = sorted(set(hidden_items))
                if provider is not None and hidden:
                    entries.append({"provider": provider, "hidden": hidden})
            entries.sort(key=lambda item: str(item["provider"]))
            merged[key] = entries
        elif key == "contextCompactionSizes":
            if not isinstance(value, list):
                errors.append("server.json.contextCompactionSizes: expected JSON array")
                continue
            seen_providers: set[str] = set()
            for item in value:
                entry = _check_dict(item, "server.json.contextCompactionSizes[]", errors)
                if entry is None:
                    continue
                if set(entry.keys()) != {"provider", "tokens"}:
                    errors.append(
                        "server.json.contextCompactionSizes[]: expected exact keys 'provider' and 'tokens'"
                    )
                    continue
                provider = _check_str(
                    entry["provider"],
                    "server.json.contextCompactionSizes[].provider",
                    errors,
                )
                if provider is None:
                    continue
                if provider not in CONTEXT_COMPACTION_SIZE_PROVIDER_SET:
                    errors.append(
                        f"server.json.contextCompactionSizes: unknown provider {provider!r}"
                    )
                    continue
                if provider in seen_providers:
                    errors.append(
                        f"server.json.contextCompactionSizes: duplicate provider {provider!r}"
                    )
                    continue
                seen_providers.add(provider)
                tokens_ok, tokens = _check_context_compaction_tokens(
                    entry["tokens"],
                    f"server.json.contextCompactionSizes[{provider!r}].tokens",
                    errors,
                )
                if provider == "claude":
                    explicit_claude_in_sizes = True
                if tokens_ok and tokens != DEFAULT_CONTEXT_COMPACTION_SIZE:
                    compaction_by_provider[provider] = tokens
        elif key == "skillLimit":
            entry = _check_dict(value, "server.json.skillLimit", errors)
            if entry is None:
                continue
            unexpected_keys = sorted(set(entry.keys()) - {"limit"})
            for bad_key in unexpected_keys:
                errors.append(f"server.json.skillLimit: unexpected key {bad_key!r}")
            if "limit" not in entry:
                errors.append("server.json.skillLimit: missing required key 'limit'")
                continue
            limit_val = entry["limit"]
            if not is_valid_agent_skill_limit(limit_val):
                allowed = ", ".join(str(item) for item in AGENT_SKILL_LIMITS)
                errors.append(
                    f"server.json.skillLimit.limit: expected one of {allowed}"
                )
                continue
            merged[key] = {"limit": limit_val}
        elif isinstance(DEFAULT_SERVER_PREFERENCES[key], dict):
            if not isinstance(value, dict):
                errors.append(f"server.json.{key}: expected JSON object")
                continue
            if key == "agentDefaults" and "allowNewChat" in value:
                _check_bool(
                    value["allowNewChat"],
                    "server.json.agentDefaults.allowNewChat",
                    errors,
                )
            merged[key] = {**merged[key], **copy.deepcopy(value)}
        else:
            merged[key] = copy.deepcopy(value)
    if has_legacy_claude:
        legacy_ok, legacy_claude = _check_context_compaction_tokens(
            server["claudeCompactWindow"],
            "server.json.claudeCompactWindow",
            errors,
        )
        if explicit_claude_in_sizes:
            errors.append(
                "server.json: cannot set both claudeCompactWindow and contextCompactionSizes entry for 'claude'"
            )
        elif legacy_ok and legacy_claude != DEFAULT_CONTEXT_COMPACTION_SIZE:
            compaction_by_provider["claude"] = legacy_claude
    raise_if_errors(errors, error_cls=PlanError)
    merged["contextCompactionSizes"] = [
        {"provider": provider, "tokens": compaction_by_provider[provider]}
        for provider in sorted(compaction_by_provider)
    ]
    return merged


def normalize_vault_for_plan(vault: dict[str, Any]) -> dict[str, Any]:
    return {
        "logins": copy.deepcopy(list(vault.get("logins", []))),
        "cards": copy.deepcopy(list(vault.get("cards", []))),
        "contact_info": copy.deepcopy(list(vault.get("contact_info", []))),
        "api_keys": {str(k): str(v) for k, v in sorted(vault.get("api_keys", {}).items())},
    }


def _validate_webhook_config(
    raw_webhook: Any,
    label: str,
    errors: list[str],
) -> None:
    webhook = _check_dict(raw_webhook, label, errors)
    if webhook is None:
        return
    for bad_key in sorted(set(webhook.keys()) - WEBHOOK_ALLOWED_KEYS):
        errors.append(f"{label}: unexpected key {bad_key!r}")
    if "eventType" in webhook and webhook["eventType"] is not None:
        event_type = _check_str(webhook["eventType"], f"{label}.eventType", errors)
        if event_type is not None and not is_valid_webhook_event_type(event_type):
            errors.append(
                f"{label}.eventType: expected null or non-empty NFC string "
                f"up to {WEBHOOK_EVENT_TYPE_MAX_LENGTH} characters"
            )
    if "filters" in webhook:
        raw_filters = _check_list(webhook["filters"], f"{label}.filters", errors)
        if raw_filters is not None:
            if len(raw_filters) > WEBHOOK_MAX_FILTERS:
                errors.append(
                    f"{label}.filters: exceeds maximum of {WEBHOOK_MAX_FILTERS} filters"
                )
            for f_idx, raw_filter in enumerate(raw_filters):
                f_label = f"{label}.filters[{f_idx}]"
                filt = _check_dict(raw_filter, f_label, errors)
                if filt is None:
                    continue
                if set(filt.keys()) != WEBHOOK_FILTER_ALLOWED_KEYS:
                    errors.append(
                        f"{f_label}: expected exact keys 'pointer' and 'value'"
                    )
                    continue
                if not is_valid_webhook_filter_pointer(filt["pointer"]):
                    errors.append(
                        f"{f_label}.pointer: expected valid RFC 6901 JSON Pointer "
                        f"up to {WEBHOOK_FILTER_POINTER_MAX_LENGTH} characters"
                    )
                if not is_valid_webhook_filter_value(filt["value"]):
                    errors.append(
                        f"{f_label}.value: expected JSON scalar (null, boolean, string, or finite number)"
                    )


def _validate_routines(
    routines: Any,
    label: str,
    seen_keys: set[str],
    errors: list[str],
    *,
    is_agent: bool,
    seen_webhook_folded: set[str] | None = None,
) -> list[dict[str, Any]]:
    items = _check_list(routines, label, errors)
    if items is None:
        return []
    validated: list[dict[str, Any]] = []
    for index, raw in enumerate(items):
        entry_label = f"{label}[{index}]"
        entry = _check_dict(raw, entry_label, errors)
        if entry is None:
            continue
        has_schedule = "schedule" in entry
        has_webhook = "webhook" in entry
        r_key = _check_nonempty_nfc_str(entry.get("key"), f"{entry_label}.key", errors)
        if r_key is not None:
            if r_key in seen_keys:
                errors.append(f"{label}: duplicate routine key {r_key!r}")
            else:
                seen_keys.add(r_key)
                if has_webhook and seen_webhook_folded is not None:
                    folded = r_key.casefold()
                    if folded in seen_webhook_folded:
                        errors.append(
                            f"{label}: case-fold colliding webhook routine key {r_key!r}"
                        )
                    else:
                        seen_webhook_folded.add(folded)
        _check_str(entry.get("name", ""), f"{entry_label}.name", errors)
        _check_str(entry.get("instruction", ""), f"{entry_label}.instruction", errors)
        if "active" in entry:
            active_val = _check_bool(entry["active"], f"{entry_label}.active", errors)
            if active_val is False:
                errors.append(
                    f"{entry_label}.active: inactive routines (active=false) are not supported; "
                    "only active recurring and webhook routines are managed by openbot-setup"
                )
        _check_nonempty_nfc_str(entry.get("timezone"), f"{entry_label}.timezone", errors)
        if has_schedule and has_webhook:
            errors.append(f"{entry_label}: cannot set both 'schedule' and 'webhook'")
        elif has_webhook:
            _validate_webhook_config(entry["webhook"], f"{entry_label}.webhook", errors)
        elif has_schedule:
            schedule = _check_dict(entry.get("schedule"), f"{entry_label}.schedule", errors)
            if schedule is not None:
                schedule_kind = _check_nonempty_nfc_str(
                    schedule.get("kind"),
                    f"{entry_label}.schedule.kind",
                    errors,
                )
                if schedule_kind == ONE_TIME_ROUTINE_SCHEDULE_KIND:
                    errors.append(
                        f"{entry_label}.schedule.kind: one-time routines ('{ONE_TIME_ROUTINE_SCHEDULE_KIND}') "
                        "are not supported; only active recurring and webhook routines are managed by openbot-setup"
                    )
        else:
            errors.append(f"{entry_label}: expected either 'schedule' or 'webhook'")
        if "limitPolicy" in entry and entry["limitPolicy"] not in {"wait", "skip"}:
            errors.append(f"{entry_label}.limitPolicy: unsupported value")
        if "missedPolicy" in entry and entry["missedPolicy"] not in {"skip", "run-once"}:
            errors.append(f"{entry_label}.missedPolicy: unsupported value")
        if is_agent and "runIn" in entry and entry["runIn"] not in {"chat", "thread"}:
            errors.append(f"{entry_label}.runIn: unsupported value")
        validated.append(copy.deepcopy(entry))
    return validated


def _validate_agent_memory_source(
    prefs: dict[str, Any],
    label: str,
    errors: list[str],
) -> None:
    if "memory" in prefs:
        _check_bool(
            prefs["memory"],
            f"{label}.preferences.memory",
            errors,
        )
    if "memorySource" not in prefs:
        return
    ms_label = f"{label}.preferences.memorySource"
    if prefs.get("memory") is False:
        errors.append(
            f"{label}.preferences: cannot set both memory=false and memorySource"
        )
    raw_ms = _check_dict(prefs["memorySource"], ms_label, errors)
    if raw_ms is None:
        return
    unexpected_ms_keys = sorted(
        set(raw_ms.keys()) - AGENT_MEMORY_SOURCE_ALLOWED_KEYS
    )
    for bad_key in unexpected_ms_keys:
        errors.append(f"{ms_label}: unexpected key {bad_key!r}")
    app = _check_str(raw_ms.get("app"), f"{ms_label}.app", errors)
    if app is not None and app not in AGENT_MEMORY_APP_SET:
        allowed_apps = ", ".join(repr(item) for item in AGENT_MEMORY_APPS)
        errors.append(f"{ms_label}.app: expected one of {allowed_apps}")
        app = None
    if "url" in raw_ms:
        url_val = _check_str(raw_ms["url"], f"{ms_label}.url", errors)
        if url_val is not None:
            if not is_valid_memory_app_url(url_val):
                errors.append(
                    f"{ms_label}.url: expected valid http or https URL "
                    f"without credentials, fragment, control characters, "
                    f"or exceeding {AGENT_MEMORY_URL_MAX_LENGTH} characters"
                )
            elif (
                app is not None
                and app not in AGENT_MEMORY_SELF_HOSTED_APPS
                and url_val != AGENT_MEMORY_APP_URLS[app]
            ):
                errors.append(
                    f"{ms_label}.url: custom URL is only supported for 'hindsight'"
                )
    if "apiKey" in raw_ms:
        key_val = _check_str(raw_ms["apiKey"], f"{ms_label}.apiKey", errors)
        if app is not None and app not in AGENT_MEMORY_SELF_HOSTED_APPS:
            errors.append(
                f"{ms_label}.apiKey: API key is only supported for 'hindsight'"
            )
        elif key_val is not None and not is_valid_agent_memory_api_key(key_val):
            errors.append(
                f"{ms_label}.apiKey: expected non-empty trimmed string "
                f"without control characters up to {AGENT_MEMORY_API_KEY_MAX_LENGTH} characters"
            )
    if "bankId" in raw_ms:
        bank_val = _check_str(raw_ms["bankId"], f"{ms_label}.bankId", errors)
        if app is not None and app != "hindsight":
            errors.append(
                f"{ms_label}.bankId: bankId is only supported for 'hindsight'"
            )
        elif bank_val is not None and not is_valid_agent_memory_bank_id(bank_val):
            errors.append(
                f"{ms_label}.bankId: expected non-empty trimmed string "
                f"without control characters up to {AGENT_MEMORY_BANK_ID_LIMIT} characters"
            )


def _load_agents(
    agents_root: Path,
    shared_skills: dict[str, Path] | None,
    errors: list[str],
) -> tuple[list[dict[str, Any]], dict[str, str], set[str], set[str], set[str]]:
    agents: list[dict[str, Any]] = []
    agent_instructions: dict[str, str] = {}
    agent_keys_folded: set[str] = set()
    agent_key_set: set[str] = set()
    agent_routine_keys: set[str] = set()
    agent_webhook_folded: set[str] = set()
    referenced_managed_slugs: set[str] = set()
    allowed_agent_files = {AGENT_METADATA_FILENAME, AGENT_INSTRUCTIONS_FILENAME}

    for entry in sorted(agents_root.iterdir(), key=lambda p: p.name):
        if entry.name == ".DS_Store":
            continue
        if entry.name.startswith("."):
            errors.append(f"agents/{entry.name}: hidden entries are not allowed in agents/")
            continue
        if entry.is_symlink() or not is_regular_directory(entry):
            errors.append(f"agents/{entry.name}: expected regular agent directory")
            continue
        key = entry.name
        if not is_valid_agent_key(key):
            errors.append(
                f"agents/{key}: agent directory name must use lowercase kebab-case"
            )
            continue
        folded = key.casefold()
        if folded in agent_keys_folded:
            errors.append(f"agents: duplicate key {key!r}")
            continue
        agent_keys_folded.add(folded)
        agent_key_set.add(key)

        for child in sorted(entry.iterdir(), key=lambda p: p.name):
            if child.name == ".DS_Store":
                continue
            if child.is_symlink() or not is_regular_file(child):
                errors.append(f"agents/{key}/{child.name}: expected regular file")
            elif child.name not in allowed_agent_files:
                errors.append(f"agents/{key}/{child.name}: unexpected file in agent directory")

        instructions_path = entry / AGENT_INSTRUCTIONS_FILENAME
        if instructions_path.exists() and not instructions_path.is_symlink() and is_regular_file(instructions_path):
            try:
                instr_text = read_utf8_text(
                    instructions_path,
                    f"agents/{key}/{AGENT_INSTRUCTIONS_FILENAME}",
                )
            except ExportError as exc:
                errors.extend(exc.errors)
            else:
                if len(instr_text) > MAX_AGENT_INSTRUCTIONS_CHARS:
                    errors.append(
                        f"agents/{key}/{AGENT_INSTRUCTIONS_FILENAME}: exceeds maximum length of {MAX_AGENT_INSTRUCTIONS_CHARS} characters"
                    )
                elif instr_text:
                    agent_instructions[key] = instr_text

        metadata_path = entry / AGENT_METADATA_FILENAME
        label = f"agents/{key}/{AGENT_METADATA_FILENAME}"
        if not is_regular_file(metadata_path):
            if not metadata_path.exists() and not metadata_path.is_symlink():
                errors.append(f"{label}: missing required metadata.json")
            continue
        ok, raw_parsed = _read_plan_json(metadata_path, label, errors)
        if not ok:
            continue
        raw_agent = _check_dict(raw_parsed, label, errors)
        if raw_agent is None:
            continue
        if "key" in raw_agent:
            errors.append(
                f"{label}: omit 'key'; directory name {key!r} is the agent key"
            )
        agent = {"key": key, **copy.deepcopy(raw_agent)}

        _check_str(agent.get("name"), f"{label}.name", errors)
        if "skills" in agent:
            skills_list = _check_list(agent["skills"], f"{label}.skills", errors)
            if skills_list is not None:
                seen_agent_skills: set[str] = set()
                for s_idx, skill_path in enumerate(skills_list):
                    ref = _check_str(skill_path, f"{label}.skills[{s_idx}]", errors)
                    if ref is None:
                        continue
                    if not ref:
                        errors.append(f"{label}.skills[{s_idx}]: expected non-empty skill reference")
                        continue
                    if unicodedata.normalize("NFC", ref) != ref:
                        errors.append(f"{label}.skills[{s_idx}]: skill name must use NFC: {ref!r}")
                        continue
                    if "/" in ref or "\\" in ref or ref in {".", ".."}:
                        errors.append(f"{label}.skills[{s_idx}]: invalid managed skill name {ref!r}")
                        continue
                    if ref in seen_agent_skills:
                        errors.append(f"{label}.skills[{s_idx}]: duplicate skill {ref!r}")
                        continue
                    if shared_skills is not None and ref not in shared_skills:
                        errors.append(
                            f"{label}.skills[{s_idx}]: shared skill {ref!r} not found under skills/"
                        )
                        continue
                    seen_agent_skills.add(ref)
                    referenced_managed_slugs.add(ref)
        if "mcpServers" in agent:
            mcp_list = _check_list(agent["mcpServers"], f"{label}.mcpServers", errors)
            if mcp_list is not None:
                seen_agent_mcps: set[str] = set()
                for m_idx, raw_mcp_name in enumerate(mcp_list):
                    mcp_name = _check_nonempty_nfc_str(
                        raw_mcp_name,
                        f"{label}.mcpServers[{m_idx}]",
                        errors,
                    )
                    if mcp_name is None:
                        continue
                    if mcp_name in seen_agent_mcps:
                        errors.append(f"{label}.mcpServers[{m_idx}]: duplicate MCP server {mcp_name!r}")
                        continue
                    seen_agent_mcps.add(mcp_name)
        _validate_routines(
            agent.get("routines", []),
            f"{label}.routines",
            agent_routine_keys,
            errors,
            is_agent=True,
            seen_webhook_folded=agent_webhook_folded,
        )
        if "oneTimeRoutines" in agent:
            errors.append(
                f"{label}.oneTimeRoutines: one-time routines are not supported; "
                "remove 'oneTimeRoutines' or re-run 'openbot-setup export'"
            )
        prefs = _check_dict(agent.get("preferences", {}), f"{label}.preferences", errors)
        if prefs is not None:
            _validate_agent_memory_source(prefs, label, errors)
            if "allowNewChat" in prefs:
                _check_bool(
                    prefs["allowNewChat"],
                    f"{label}.preferences.allowNewChat",
                    errors,
                )
            if "pinned" in prefs:
                _check_bool(prefs["pinned"], f"{label}.preferences.pinned", errors)
            if "apiKeyNames" in prefs:
                key_names_list = _check_list(
                    prefs["apiKeyNames"],
                    f"{label}.preferences.apiKeyNames",
                    errors,
                )
                if key_names_list is not None:
                    for k_idx, key_name in enumerate(key_names_list):
                        name_str = _check_str(
                            key_name,
                            f"{label}.preferences.apiKeyNames[{k_idx}]",
                            errors,
                        )
                        if name_str is not None and not API_KEY_NAME_PATTERN.match(name_str):
                            errors.append(
                                f"{label}.preferences.apiKeyNames[{k_idx}]: invalid API key name {name_str!r}"
                            )
        agents.append(copy.deepcopy(agent))

    return agents, agent_instructions, agent_key_set, agent_routine_keys, referenced_managed_slugs


def _load_channels(
    path: Path,
    agent_key_set: set[str],
    agents_available: bool,
    errors: list[str],
) -> tuple[list[dict[str, Any]], set[str], bool]:
    ok, raw_parsed = _read_plan_json(path, "channels.json", errors)
    if not ok:
        return [], set(), False
    raw_channels = _check_list(raw_parsed, "channels.json", errors)
    if raw_channels is None:
        return [], set(), False
    if len(raw_channels) > MAX_CHANNELS:
        errors.append(f"channels.json: exceeds maximum of {MAX_CHANNELS} channels")
    channels: list[dict[str, Any]] = []
    channel_keys_folded: set[str] = set()
    channel_key_set: set[str] = set()
    channel_routine_keys: set[str] = set()
    channel_webhook_folded: set[str] = set()
    for index, raw_channel in enumerate(raw_channels):
        label = f"channels.json[{index}]"
        channel = _check_dict(raw_channel, label, errors)
        if channel is None:
            continue
        key = _check_nonempty_nfc_str(channel.get("key"), f"{label}.key", errors)
        if key is not None:
            folded = key.casefold()
            if folded in channel_keys_folded:
                errors.append(f"channels.json: duplicate key {key!r}")
            else:
                channel_keys_folded.add(folded)
                channel_key_set.add(key)
        _check_str(channel.get("name"), f"{label}.name", errors)
        members = _check_list(channel.get("members"), f"{label}.members", errors)
        if members is not None:
            if not members:
                errors.append(f"{label}.members: channel must have at least one member")
            for m_idx, member_key in enumerate(members):
                mk = _check_str(member_key, f"{label}.members[{m_idx}]", errors)
                if mk is not None and agents_available and mk not in agent_key_set:
                    errors.append(f"{label}.members[{m_idx}]: unknown agent key {mk!r}")
        lead = channel.get("lead")
        if lead is not None:
            lead_key = _check_str(lead, f"{label}.lead", errors)
            if lead_key is not None and agents_available and lead_key not in agent_key_set:
                errors.append(f"{label}.lead: unknown agent key {lead_key!r}")
        _validate_routines(
            channel.get("routines", []),
            f"{label}.routines",
            channel_routine_keys,
            errors,
            is_agent=False,
            seen_webhook_folded=channel_webhook_folded,
        )
        if "oneTimeRoutines" in channel:
            errors.append(
                f"{label}.oneTimeRoutines: one-time routines are not supported; "
                "remove 'oneTimeRoutines' or re-run 'openbot-setup export'"
            )
        if "pinned" in channel:
            _check_bool(channel["pinned"], f"{label}.pinned", errors)
        if "retryRule" in channel and not is_valid_channel_retry_rule(channel["retryRule"]):
            allowed_rules = ", ".join(repr(rule) for rule in CHANNEL_RETRY_RULES)
            errors.append(f"{label}.retryRule: expected one of {allowed_rules}")
        if "parallelLimit" in channel and not is_valid_channel_parallel_limit(channel["parallelLimit"]):
            errors.append(
                f"{label}.parallelLimit: expected integer between "
                f"{CHANNEL_PARALLEL_LIMIT_MIN} and {CHANNEL_PARALLEL_LIMIT_MAX}"
            )
        if "assignmentLimit" in channel and not is_valid_channel_assignment_limit(channel["assignmentLimit"]):
            errors.append(
                f"{label}.assignmentLimit: expected integer between "
                f"{CHANNEL_ASSIGNMENT_LIMIT_MIN} and {CHANNEL_ASSIGNMENT_LIMIT_MAX}"
            )
        channels.append(copy.deepcopy(channel))
    return channels, channel_key_set, True


def _load_mcp(
    path: Path,
    agents: list[dict[str, Any]],
    errors: list[str],
) -> list[dict[str, Any]]:
    ok, raw_parsed = _read_plan_json(path, "mcp.json", errors)
    if not ok:
        return []
    raw_mcp = _check_list(raw_parsed, "mcp.json", errors)
    if raw_mcp is None:
        return []
    mcp: list[dict[str, Any]] = []
    mcp_names_folded: set[str] = set()
    mcp_allow_all_by_name: dict[str, bool] = {}
    for index, raw_server in enumerate(raw_mcp):
        label = f"mcp.json[{index}]"
        server = _check_dict(raw_server, label, errors)
        if server is None:
            continue
        name = _check_nonempty_nfc_str(server.get("name"), f"{label}.name", errors)
        if name is not None:
            folded = name.casefold()
            if folded in RESERVED_MCP_SERVER_NAMES:
                errors.append(f"{label}.name: {name!r} is reserved by OpenBot")
            if folded in mcp_names_folded:
                errors.append(f"mcp.json: duplicate server name {name!r}")
            else:
                mcp_names_folded.add(folded)
        transport = _check_str(server.get("transport"), f"{label}.transport", errors)
        if transport is not None and transport not in {"stdio", "http"}:
            errors.append(f"{label}.transport: unsupported value {transport!r}")
        _check_bool(server.get("enabled"), f"{label}.enabled", errors)
        _check_str(server.get("command", ""), f"{label}.command", errors)
        _check_list(server.get("args", []), f"{label}.args", errors)
        _check_list(server.get("env", []), f"{label}.env", errors)
        _check_list(server.get("envPassthrough", []), f"{label}.envPassthrough", errors)
        _check_str(server.get("workingDirectory", ""), f"{label}.workingDirectory", errors)
        _check_str(server.get("url", ""), f"{label}.url", errors)
        _check_list(server.get("headers", []), f"{label}.headers", errors)
        if "allowAllAgents" in server:
            _check_bool(server["allowAllAgents"], f"{label}.allowAllAgents", errors)
        if name is not None and name not in mcp_allow_all_by_name:
            mcp_allow_all_by_name[name] = bool(server.get("allowAllAgents", False))
        mcp.append(copy.deepcopy(server))

    for agent in agents:
        key = str(agent["key"])
        raw_agent_mcps = agent.get("mcpServers", [])
        if not isinstance(raw_agent_mcps, list):
            continue
        checked: set[str] = set()
        for mcp_name in raw_agent_mcps:
            if (
                not isinstance(mcp_name, str)
                or not mcp_name.strip()
                or unicodedata.normalize("NFC", mcp_name) != mcp_name
                or mcp_name in checked
            ):
                continue
            checked.add(mcp_name)
            if mcp_name not in mcp_allow_all_by_name:
                errors.append(
                    f"agents/{key}/{AGENT_METADATA_FILENAME}.mcpServers: unknown MCP server {mcp_name!r}"
                )
            elif mcp_allow_all_by_name[mcp_name]:
                errors.append(
                    f"agents/{key}/{AGENT_METADATA_FILENAME}.mcpServers: {mcp_name!r} cannot be listed because mcp.json sets allowAllAgents=true"
                )
    return mcp


def _load_workflows(
    path: Path,
    agent_key_set: set[str],
    agents_available: bool,
    channel_key_set: set[str],
    channels_available: bool,
    errors: list[str],
) -> list[dict[str, Any]]:
    ok, raw_parsed = _read_plan_json(path, "workflows.json", errors)
    if not ok:
        return []
    raw_workflows = _check_list(raw_parsed, "workflows.json", errors)
    if raw_workflows is None:
        return []
    if len(raw_workflows) > MAX_WORKFLOWS:
        errors.append(f"workflows.json: exceeds maximum of {MAX_WORKFLOWS} workflows")
    workflows: list[dict[str, Any]] = []
    workflow_titles_folded: set[str] = set()
    for index, raw_wf in enumerate(raw_workflows):
        label = f"workflows.json[{index}]"
        wf = _check_dict(raw_wf, label, errors)
        if wf is None:
            continue
        title = _check_nonempty_nfc_str(wf.get("title"), f"{label}.title", errors)
        if title is not None:
            if len(title) > 160:
                errors.append(f"{label}.title: exceeds 160 characters")
            folded = title.casefold()
            if folded in workflow_titles_folded:
                errors.append(f"workflows.json: duplicate workflow title {title!r}")
            else:
                workflow_titles_folded.add(folded)
        if wf.get("format") != 1:
            errors.append(f"{label}.format: expected 1")
        graph = _check_dict(wf.get("graph"), f"{label}.graph", errors)
        if graph is not None:
            nodes = _check_list(graph.get("nodes"), f"{label}.graph.nodes", errors)
            _check_list(graph.get("edges"), f"{label}.graph.edges", errors)
            _check_list(graph.get("strokes", []), f"{label}.graph.strokes", errors)
            if nodes is not None:
                for n_idx, raw_node in enumerate(nodes):
                    n_label = f"{label}.graph.nodes[{n_idx}]"
                    node = _check_dict(raw_node, n_label, errors)
                    if node is None:
                        continue
                    _check_nonempty_nfc_str(node.get("id"), f"{n_label}.id", errors)
                    _check_nonempty_nfc_str(node.get("kind"), f"{n_label}.kind", errors)
                    at = _check_dict(node.get("at"), f"{n_label}.at", errors)
                    if at is not None:
                        _check_number(at.get("x"), f"{n_label}.at.x", errors)
                        _check_number(at.get("y"), f"{n_label}.at.y", errors)
                    fields = _check_dict(node.get("fields"), f"{n_label}.fields", errors)
                    if fields is not None:
                        if isinstance(fields.get("agentId"), str) and fields["agentId"]:
                            if agents_available and fields["agentId"] not in agent_key_set:
                                errors.append(
                                    f"{n_label}.fields.agentId: unknown agent key {fields['agentId']!r}"
                                )
                        if isinstance(fields.get("channelId"), str) and fields["channelId"]:
                            if channels_available and fields["channelId"] not in channel_key_set:
                                errors.append(
                                    f"{n_label}.fields.channelId: unknown channel key {fields['channelId']!r}"
                                )
        workflows.append(copy.deepcopy(wf))
    return workflows


def _load_settings(
    path: Path,
    agent_key_set: set[str],
    agents_available: bool,
    channel_key_set: set[str],
    channels_available: bool,
    agent_routine_keys: set[str],
    errors: list[str],
) -> dict[str, Any]:
    ok, raw_parsed = _read_plan_json(path, "settings.json", errors)
    if not ok:
        return {}
    settings = _check_dict(raw_parsed, "settings.json", errors)
    if settings is None:
        return {}

    custom_providers = _check_list(
        settings.get("customProviders", []),
        "settings.json.customProviders",
        errors,
    )
    if custom_providers is not None:
        provider_ids: set[str] = set()
        for index, raw_provider in enumerate(custom_providers):
            label = f"settings.json.customProviders[{index}]"
            provider = _check_dict(raw_provider, label, errors)
            if provider is None:
                continue
            pid = _check_nonempty_nfc_str(provider.get("id"), f"{label}.id", errors)
            if pid is not None:
                if pid in provider_ids:
                    errors.append(f"settings.json.customProviders: duplicate id {pid!r}")
                else:
                    provider_ids.add(pid)
            _check_str(provider.get("name", ""), f"{label}.name", errors)
            _check_str(provider.get("baseUrl", ""), f"{label}.baseUrl", errors)
            _check_list(provider.get("models", []), f"{label}.models", errors)

    custom_agents = _check_list(
        settings.get("customAgents", []),
        "settings.json.customAgents",
        errors,
    )
    if custom_agents is not None:
        custom_agent_ids: set[str] = set()
        for index, raw_custom_agent in enumerate(custom_agents):
            label = f"settings.json.customAgents[{index}]"
            ca = _check_dict(raw_custom_agent, label, errors)
            if ca is None:
                continue
            cid = _check_nonempty_nfc_str(ca.get("id"), f"{label}.id", errors)
            if cid is not None:
                if cid in custom_agent_ids:
                    errors.append(f"settings.json.customAgents: duplicate id {cid!r}")
                else:
                    custom_agent_ids.add(cid)
            _check_str(ca.get("name", ""), f"{label}.name", errors)
            _check_str(ca.get("command", ""), f"{label}.command", errors)
            _check_list(ca.get("args", []), f"{label}.args", errors)
            _check_list(ca.get("envNames", []), f"{label}.envNames", errors)
            _check_dict(ca.get("env", {}), f"{label}.env", errors)

    raw_sections = _check_list(
        settings.get("sidebarSections", []),
        "settings.json.sidebarSections",
        errors,
    )
    if raw_sections is not None:
        if len(raw_sections) > SIDEBAR_SECTIONS_LIMIT:
            errors.append(
                f"settings.json.sidebarSections: exceeds maximum of {SIDEBAR_SECTIONS_LIMIT} sections"
            )
        section_names_folded: set[str] = set()
        section_names_exact: set[str] = set()
        parent_by_name: dict[str, str] = {}
        assigned_agent_keys: set[str] = set()
        assigned_channel_keys: set[str] = set()
        for index, raw_section in enumerate(raw_sections):
            label = f"settings.json.sidebarSections[{index}]"
            section = _check_dict(raw_section, label, errors)
            if section is None:
                continue
            sec_name = _check_nonempty_nfc_str(section.get("name"), f"{label}.name", errors)
            valid_sec_name = False
            if sec_name is not None:
                if sec_name != sec_name.strip():
                    errors.append(
                        f"{label}.name: section name must not have leading or trailing whitespace"
                    )
                if len(sec_name) > SIDEBAR_SECTION_NAME_LIMIT:
                    errors.append(
                        f"{label}.name: exceeds maximum length of {SIDEBAR_SECTION_NAME_LIMIT} characters"
                    )
                folded = sec_name.casefold()
                if folded in section_names_folded:
                    errors.append(f"settings.json.sidebarSections: duplicate name {sec_name!r}")
                else:
                    section_names_folded.add(folded)
                    section_names_exact.add(sec_name)
                    valid_sec_name = True
            if "parent" in section and section["parent"] is not None:
                parent_val = _check_nonempty_nfc_str(
                    section["parent"],
                    f"{label}.parent",
                    errors,
                )
                if valid_sec_name and sec_name is not None and parent_val is not None:
                    parent_by_name[sec_name] = parent_val
            agent_keys_list = _check_list(
                section.get("agentKeys", []),
                f"{label}.agentKeys",
                errors,
            )
            if agent_keys_list is not None:
                for ak_idx, raw_ak in enumerate(agent_keys_list):
                    ak = _check_str(raw_ak, f"{label}.agentKeys[{ak_idx}]", errors)
                    if ak is None:
                        continue
                    if agents_available and ak not in agent_key_set:
                        errors.append(f"{label}.agentKeys[{ak_idx}]: unknown agent key {ak!r}")
                    elif ak in assigned_agent_keys:
                        errors.append(
                            f"{label}.agentKeys[{ak_idx}]: duplicate agent key {ak!r} in sidebarSections"
                        )
                    else:
                        assigned_agent_keys.add(ak)
            channel_keys_list = _check_list(
                section.get("channelKeys", []),
                f"{label}.channelKeys",
                errors,
            )
            if channel_keys_list is not None:
                for ck_idx, raw_ck in enumerate(channel_keys_list):
                    ck = _check_str(raw_ck, f"{label}.channelKeys[{ck_idx}]", errors)
                    if ck is None:
                        continue
                    if channels_available and ck not in channel_key_set:
                        errors.append(f"{label}.channelKeys[{ck_idx}]: unknown channel key {ck!r}")
                    elif ck in assigned_channel_keys:
                        errors.append(
                            f"{label}.channelKeys[{ck_idx}]: duplicate channel key {ck!r} in sidebarSections"
                        )
                    else:
                        assigned_channel_keys.add(ck)

        valid_parents: dict[str, str] = {}
        for sec_name, parent_name in parent_by_name.items():
            if parent_name not in section_names_exact:
                errors.append(
                    f"settings.json.sidebarSections: unknown parent {parent_name!r} for {sec_name!r}"
                )
            elif parent_name == sec_name:
                errors.append(
                    f"settings.json.sidebarSections: section {sec_name!r} cannot be its own parent"
                )
            else:
                valid_parents[sec_name] = parent_name

        for sec_name in valid_parents:
            visited = {sec_name}
            depth = 0
            cur: str | None = valid_parents.get(sec_name)
            while cur is not None:
                if cur in visited:
                    errors.append(
                        f"settings.json.sidebarSections: cycle involving {sec_name!r}"
                    )
                    break
                visited.add(cur)
                depth += 1
                if depth >= SIDEBAR_MAX_FOLDER_DEPTH:
                    errors.append(
                        f"settings.json.sidebarSections: folder {sec_name!r} exceeds maximum nesting depth of {SIDEBAR_MAX_FOLDER_DEPTH}"
                    )
                    break
                cur = valid_parents.get(cur)

    raw_flows = _check_list(
        settings.get("routineFlows", []),
        "settings.json.routineFlows",
        errors,
    )
    if raw_flows is not None:
        for index, raw_flow in enumerate(raw_flows):
            label = f"settings.json.routineFlows[{index}]"
            flow = _check_dict(raw_flow, label, errors)
            if flow is None:
                continue
            r_key = _check_nonempty_nfc_str(flow.get("routineKey"), f"{label}.routineKey", errors)
            if r_key is not None and agents_available and r_key not in agent_routine_keys:
                errors.append(f"{label}.routineKey: unknown routine key {r_key!r}")
            from_key = _check_str(flow.get("fromAgentKey"), f"{label}.fromAgentKey", errors)
            to_key = _check_str(flow.get("toAgentKey"), f"{label}.toAgentKey", errors)
            if from_key is not None and agents_available and from_key not in agent_key_set:
                errors.append(f"{label}.fromAgentKey: unknown agent key {from_key!r}")
            if to_key is not None and agents_available and to_key not in agent_key_set:
                errors.append(f"{label}.toAgentKey: unknown agent key {to_key!r}")
            if from_key is not None and to_key is not None and from_key == to_key:
                errors.append(f"{label}: fromAgentKey and toAgentKey must differ")
            _check_str(flow.get("instruction", ""), f"{label}.instruction", errors)

    if "routineFlowPositions" in settings:
        raw_positions = _check_list(
            settings["routineFlowPositions"],
            "settings.json.routineFlowPositions",
            errors,
        )
        if raw_positions is not None:
            for index, raw_pos in enumerate(raw_positions):
                label = f"settings.json.routineFlowPositions[{index}]"
                pos = _check_dict(raw_pos, label, errors)
                if pos is None:
                    continue
                ak = _check_str(pos.get("agentKey"), f"{label}.agentKey", errors)
                if ak is not None and agents_available and ak not in agent_key_set:
                    errors.append(f"{label}.agentKey: unknown agent key {ak!r}")
                node_key = _check_nonempty_nfc_str(pos.get("nodeKey"), f"{label}.nodeKey", errors)
                if node_key is not None and agents_available:
                    if node_key.startswith("agent:") and node_key[6:] not in agent_key_set:
                        errors.append(f"{label}.nodeKey: unknown agent key {node_key[6:]!r}")
                    if node_key.startswith("routine:") and node_key[8:] not in agent_routine_keys:
                        errors.append(f"{label}.nodeKey: unknown routine key {node_key[8:]!r}")
                _check_number(pos.get("x"), f"{label}.x", errors)
                _check_number(pos.get("y"), f"{label}.y", errors)

    _check_list(settings.get("cleared", []), "settings.json.cleared", errors)
    return settings


def _load_server(path: Path, errors: list[str]) -> dict[str, Any]:
    ok, raw_parsed = _read_plan_json(path, "server.json", errors)
    if not ok:
        return {}
    raw_server = _check_dict(raw_parsed, "server.json", errors)
    if raw_server is None:
        return {}
    try:
        return normalize_server_for_plan(raw_server)
    except PlanError as exc:
        errors.extend(exc.errors)
        return {}


def _load_vault(
    path: Path,
    agents: list[dict[str, Any]],
    agent_key_set: set[str],
    agents_available: bool,
    errors: list[str],
) -> dict[str, Any]:
    ok, raw_parsed = _read_plan_json(path, "vault.json", errors)
    if not ok:
        return {}
    raw_vault = _check_dict(raw_parsed, "vault.json", errors)
    if raw_vault is None:
        return {}
    expected_keys = {"logins", "cards", "contact_info", "api_keys"}
    if set(raw_vault.keys()) != expected_keys:
        errors.append(
            "vault.json: expected exact keys logins, cards, contact_info, api_keys"
        )
    for field in ("logins", "cards", "contact_info"):
        if field not in raw_vault:
            continue
        items = _check_list(raw_vault[field], f"vault.json.{field}", errors)
        if items is None:
            continue
        for idx, raw_item in enumerate(items):
            entry = _check_dict(raw_item, f"vault.json.{field}[{idx}]", errors)
            if entry is None:
                continue
            if "agents" in entry and entry["agents"] is not None:
                entry_agents = _check_list(
                    entry["agents"],
                    f"vault.json.{field}[{idx}].agents",
                    errors,
                )
                if entry_agents is not None:
                    for a_idx, ak in enumerate(entry_agents):
                        ak_str = _check_str(
                            ak,
                            f"vault.json.{field}[{idx}].agents[{a_idx}]",
                            errors,
                        )
                        if ak_str is not None and agents_available and ak_str not in agent_key_set:
                            errors.append(
                                f"vault.json.{field}[{idx}].agents[{a_idx}]: unknown agent key {ak_str!r}"
                            )
    raw_api_keys = (
        _check_dict(raw_vault["api_keys"], "vault.json.api_keys", errors)
        if "api_keys" in raw_vault
        else None
    )
    if raw_api_keys is not None:
        for k, v in raw_api_keys.items():
            name_str = _check_str(k, "vault.json.api_keys key", errors)
            if name_str is None:
                continue
            if not API_KEY_NAME_PATTERN.match(name_str):
                errors.append(f"vault.json.api_keys: invalid API key name {name_str!r}")
            _check_str(v, f"vault.json.api_keys[{name_str!r}]", errors)

        for agent in agents:
            key = str(agent["key"])
            prefs = agent.get("preferences")
            if not isinstance(prefs, dict):
                continue
            raw_names = prefs.get("apiKeyNames", [])
            if not isinstance(raw_names, list):
                continue
            for name_str in raw_names:
                if (
                    isinstance(name_str, str)
                    and API_KEY_NAME_PATTERN.match(name_str)
                    and name_str not in raw_api_keys
                ):
                    errors.append(
                        f"agents/{key}/{AGENT_METADATA_FILENAME}.preferences.apiKeyNames: {name_str!r} is missing from vault.json api_keys"
                    )
    return raw_vault


def load_desired_state(config_dir: Path) -> DesiredState:
    resolved_dir = config_dir.resolve()
    if not is_regular_directory(resolved_dir):
        raise PlanError(f"configuration directory not found: {resolved_dir}")

    errors: list[str] = []
    legacy_agents_path = resolved_dir / LEGACY_AGENTS_FILENAME
    if legacy_agents_path.exists() or legacy_agents_path.is_symlink():
        errors.append(
            "legacy agents.json is not supported; migrate agents to "
            "agents/<slug>/metadata.json and remove agents.json"
        )
    present_files: set[str] = set()
    for filename in MANAGED_EXPORT_FILES:
        if is_regular_file(resolved_dir / filename):
            present_files.add(filename)
        else:
            errors.append(f"missing required configuration file: {resolved_dir / filename}")
    agents_root = resolved_dir / AGENTS_DIRNAME
    agents_available = is_regular_directory(agents_root)
    if not agents_available:
        errors.append(f"missing required agents directory: {agents_root}")

    ignore_matcher = SkillIgnoreMatcher.from_config_dir(resolved_dir)
    shared_skills: dict[str, Path] | None
    try:
        shared_skills = index_shared_skills(resolved_dir, ignore_matcher=ignore_matcher)
    except ExportError as exc:
        errors.extend(exc.errors)
        shared_skills = None

    if agents_available:
        (
            agents,
            agent_instructions,
            agent_key_set,
            agent_routine_keys,
            referenced_managed_slugs,
        ) = _load_agents(agents_root, shared_skills, errors)
    else:
        agents, agent_instructions, agent_key_set, agent_routine_keys, referenced_managed_slugs = (
            [],
            {},
            set(),
            set(),
            set(),
        )

    if "channels.json" in present_files:
        channels, channel_key_set, channels_available = _load_channels(
            resolved_dir / "channels.json",
            agent_key_set,
            agents_available,
            errors,
        )
    else:
        channels, channel_key_set, channels_available = [], set(), False

    pinned_total = sum(
        1
        for agent in agents
        if isinstance(agent.get("preferences"), dict) and agent["preferences"].get("pinned") is True
    ) + sum(
        1 for channel in channels if channel.get("pinned") is True
    )
    if pinned_total > SIDEBAR_PIN_LIMIT:
        errors.append(
            f"sidebar pins: exceeds maximum of {SIDEBAR_PIN_LIMIT} pinned agents and channels"
        )

    webhook_routine_total = sum(
        1
        for agent in agents
        for routine in (agent.get("routines", []) if isinstance(agent.get("routines"), list) else [])
        if is_webhook_routine(routine)
    ) + sum(
        1
        for channel in channels
        for routine in (channel.get("routines", []) if isinstance(channel.get("routines"), list) else [])
        if is_webhook_routine(routine)
    )
    if webhook_routine_total > WEBHOOK_MAX_ROUTES:
        errors.append(
            f"webhook routines: exceeds maximum of {WEBHOOK_MAX_ROUTES} webhook routes"
        )

    mcp = (
        _load_mcp(resolved_dir / "mcp.json", agents, errors)
        if "mcp.json" in present_files
        else []
    )
    workflows = (
        _load_workflows(
            resolved_dir / "workflows.json",
            agent_key_set,
            agents_available,
            channel_key_set,
            channels_available,
            errors,
        )
        if "workflows.json" in present_files
        else []
    )
    settings = (
        _load_settings(
            resolved_dir / "settings.json",
            agent_key_set,
            agents_available,
            channel_key_set,
            channels_available,
            agent_routine_keys,
            errors,
        )
        if "settings.json" in present_files
        else {}
    )
    server = (
        _load_server(resolved_dir / "server.json", errors)
        if "server.json" in present_files
        else {}
    )
    raw_vault = (
        _load_vault(
            resolved_dir / "vault.json",
            agents,
            agent_key_set,
            agents_available,
            errors,
        )
        if "vault.json" in present_files
        else {}
    )

    managed_skill_digests: dict[str, str] = {}
    if shared_skills is not None:
        for slug in sorted(referenced_managed_slugs):
            try:
                probe_prefix = ignore_matcher.shared_skill_prefix(slug, shared_skills[slug])
                managed_skill_digests[slug] = skill_manifest_digest(
                    skill_tree_manifest(
                        shared_skills[slug],
                        ignore_matcher=ignore_matcher,
                        probe_prefix=probe_prefix,
                    )
                )
            except ExportError as exc:
                errors.extend(exc.errors)

    raise_if_errors(errors, error_cls=PlanError)
    assert shared_skills is not None

    def _agent_managed_digests(agent: dict[str, Any]) -> dict[str, str]:
        return {
            str(ref): managed_skill_digests[str(ref)]
            for ref in agent.get("skills", [])
            if isinstance(ref, str)
        }

    canonical_payload = {
        "agents": sorted(
            (
                {
                    "key": a["key"],
                    **normalize_agent_for_plan(
                        a,
                        managed_skill_digests=_agent_managed_digests(a),
                        instructions=agent_instructions.get(str(a["key"])),
                    ),
                }
                for a in agents
            ),
            key=lambda item: str(item["key"]),
        ),
        "channels": sorted(
            (
                {"key": c["key"], **normalize_channel_for_plan(c)}
                for c in channels
            ),
            key=lambda item: str(item["key"]),
        ),
        "mcp": [
            normalize_mcp_for_plan(m, idx)
            for idx, m in enumerate(mcp)
        ],
        "workflows": sorted(
            (
                normalize_workflow_for_plan(w)
                for w in workflows
            ),
            key=lambda item: str(item["title"]),
        ),
        "settings": normalize_settings_for_plan(settings),
        "server": server,
        "vault": normalize_vault_for_plan(raw_vault),
    }
    fingerprint = hashlib.sha256(
        json.dumps(canonical_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    return DesiredState(
        agents=tuple(agents),
        channels=tuple(channels),
        mcp=tuple(mcp),
        workflows=tuple(workflows),
        settings=copy.deepcopy(settings),
        server=server,
        vault=copy.deepcopy(raw_vault),
        fingerprint=fingerprint,
        shared_skill_paths=tuple((slug, str(path)) for slug, path in sorted(shared_skills.items())),
        managed_skill_digests=tuple(sorted(managed_skill_digests.items())),
        agent_instructions=tuple(sorted(agent_instructions.items())),
    )