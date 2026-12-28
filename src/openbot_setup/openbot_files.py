from __future__ import annotations

import copy
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .constants import (
    AGENT_API_KEYS_DIRNAME,
    AGENT_ID_PATTERN,
    AGENT_NOTIFICATION_LEVELS_FILENAME,
    API_KEY_NAME_PATTERN,
    APPROVAL_AUTOMATION_FILES,
    CONTEXT_COMPACTION_SIZE_MAX_TOKENS,
    CONTEXT_COMPACTION_SIZE_MIN_TOKENS,
    CONTEXT_COMPACTION_SIZE_PROVIDER_SET,
    CUSTOM_AGENTS_FILENAME,
    CUSTOM_PROVIDERS_FILENAME,
    DEFAULT_APPROVAL_AUTOMATION,
    DEFAULT_CONTEXT_COMPACTION_SIZE,
    DEFAULT_SERVER_PREFERENCES,
    MCP_ACCESS_AGENT_LIMIT,
    MCP_ACCESS_FILENAME,
    MCP_ACCESS_LEVELS,
    MCP_ACCESS_ROLE_LIMIT,
    MCP_ACCESS_SERVER_LIMIT,
    OWNER_KEY,
    RESERVED_AGENT_IDS,
    SERVER_PREFERENCE_FILES,
    SIDEBAR_IDENTIFIER_LIMIT,
    SIDEBAR_LAYOUT_FILENAME,
    SIDEBAR_MAX_FOLDER_DEPTH,
    SIDEBAR_PEOPLE_SECTION_ID,
    SIDEBAR_PIN_LIMIT,
    SIDEBAR_PINS_FILENAME,
    SIDEBAR_SECTIONS_LIMIT,
    SIDEBAR_SECTION_NAME_LIMIT,
    SIDEBAR_UNASSIGNED_SECTION_ID,
    UUID_V4_PATTERN,
    VAULT_FILENAME,
    WRITTEN_KEYS_FILENAME,
)
from .domain import is_valid_agent_skill_limit
from .errors import ExportError, VaultError
from .filesystem import is_regular_directory, is_regular_file, read_json_file
from .safe_storage import SafeStorageResolver


@dataclass(frozen=True)
class SidebarPinsSnapshot:
    agent_ids: frozenset[str]
    channel_ids: frozenset[str]


@dataclass(frozen=True)
class SidebarLayoutSnapshot:
    sections: tuple[dict[str, Any], ...]
    section_order: tuple[str, ...]
    assignments: dict[str, str]
    agent_order: tuple[str, ...]
    issues: tuple[str, ...] = ()


@dataclass(frozen=True)
class OpenBotFilesSnapshot:
    server_preferences: dict[str, Any]
    default_auto_approve: bool
    auto_approve_overrides: dict[str, bool]
    pinned_agent_ids: frozenset[str]
    agent_notification_levels: dict[str, str]
    sidebar_sections: tuple[dict[str, Any], ...]
    sidebar_agent_assignments: dict[str, str]
    sidebar_agent_order: tuple[str, ...]
    custom_providers: tuple[dict[str, Any], ...]
    custom_agents: tuple[dict[str, Any], ...]
    vault_logins: tuple[dict[str, Any], ...]
    vault_cards: tuple[dict[str, Any], ...]
    vault_contacts: tuple[dict[str, Any], ...]
    vault_api_keys: tuple[dict[str, Any], ...]
    plain_agent_api_keys: dict[str, dict[str, str]]
    mcp_server_agents: dict[str, frozenset[str] | None] = field(default_factory=dict)
    sidebar_section_order: tuple[str, ...] = ()
    sidebar_layout_issues: tuple[str, ...] = ()
    pinned_channel_ids: frozenset[str] = frozenset()


def _read_optional_json_object(path: Path, label: str) -> dict[str, Any] | None:
    if not path.exists() and not path.is_symlink():
        return None
    parsed = read_json_file(path, label)
    if not isinstance(parsed, dict):
        raise ExportError(f"{label}: expected JSON object at {path}")
    return parsed


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_valid_context_compaction_tokens(value: Any) -> bool:
    return value is None or (
        _is_int(value)
        and CONTEXT_COMPACTION_SIZE_MIN_TOKENS <= value <= CONTEXT_COMPACTION_SIZE_MAX_TOKENS
    )


def _read_notification_levels_file(
    data_dir: Path,
) -> tuple[str | None, dict[str, str]]:
    parsed = _read_optional_json_object(
        data_dir / AGENT_NOTIFICATION_LEVELS_FILENAME,
        "agent notification levels",
    )
    if parsed is None:
        return None, {}
    version = parsed.get("version")
    members = parsed.get("members")
    if version not in (1, 2) or not isinstance(members, dict):
        return None, {}
    owner_entry = members.get(OWNER_KEY)
    if not isinstance(owner_entry, dict):
        return None, {}
    if version == 1:
        levels = {
            str(k): str(v)
            for k, v in owner_entry.items()
            if isinstance(v, str)
        }
        return None, levels
    server_level = owner_entry.get("server")
    raw_agents = owner_entry.get("agents")
    agents = (
        {str(k): str(v) for k, v in raw_agents.items() if isinstance(v, str)}
        if isinstance(raw_agents, dict)
        else {}
    )
    return (server_level if isinstance(server_level, str) else None), agents


def read_server_preferences(data_dir: Path) -> dict[str, Any]:
    prefs = copy.deepcopy(DEFAULT_SERVER_PREFERENCES)

    tz = _read_optional_json_object(
        data_dir / SERVER_PREFERENCE_FILES["timezone"],
        "server timezone",
    )
    if tz is not None and tz.get("version") == 1:
        val = tz.get("timezone")
        if val is None or isinstance(val, str):
            prefs["timezone"] = val

    personality = _read_optional_json_object(
        data_dir / SERVER_PREFERENCE_FILES["personality"],
        "server personality",
    )
    if personality is not None and personality.get("version") == 1:
        style = personality.get("responseStyle")
        if isinstance(style, str):
            prefs["personality"] = {"responseStyle": style}

    busy = _read_optional_json_object(
        data_dir / SERVER_PREFERENCE_FILES["busyMessageMode"],
        "busy message mode",
    )
    if busy is not None and busy.get("version") == 1:
        mode = busy.get("mode")
        if isinstance(mode, str):
            prefs["busyMessageMode"] = {"mode": mode}

    agent_defaults = _read_optional_json_object(
        data_dir / SERVER_PREFERENCE_FILES["agentDefaults"],
        "agent defaults",
    )
    if (
        agent_defaults is not None
        and _is_int(agent_defaults.get("version"))
        and agent_defaults.get("version") == 1
    ):
        merged = dict(prefs["agentDefaults"])
        for bool_key in (
            "allowAutomation",
            "allowNewChat",
            "quickAcknowledgement",
            "commitCoAuthor",
        ):
            if isinstance(agent_defaults.get(bool_key), bool):
                merged[bool_key] = agent_defaults[bool_key]
        for int_key in ("planStartAfterMs", "automationRunsPerHour"):
            if _is_int(agent_defaults.get(int_key)):
                merged[int_key] = agent_defaults[int_key]
        prefs["agentDefaults"] = merged

    mem_limit = _read_optional_json_object(
        data_dir / SERVER_PREFERENCE_FILES["memoryLimit"],
        "agent memory limit",
    )
    if mem_limit is not None and mem_limit.get("version") == 1:
        if _is_int(mem_limit.get("limit")):
            prefs["memoryLimit"] = {"limit": mem_limit["limit"]}

    skill_limit = _read_optional_json_object(
        data_dir / SERVER_PREFERENCE_FILES["skillLimit"],
        "agent skill limit",
    )
    if (
        skill_limit is not None
        and _is_int(skill_limit.get("version"))
        and skill_limit.get("version") == 1
        and is_valid_agent_skill_limit(skill_limit.get("limit"))
    ):
        prefs["skillLimit"] = {"limit": skill_limit["limit"]}

    mem_review = _read_optional_json_object(
        data_dir / SERVER_PREFERENCE_FILES["memoryReview"],
        "memory review",
    )
    if mem_review is not None and mem_review.get("version") == 1:
        if _is_int(mem_review.get("interval")):
            prefs["memoryReview"] = {"interval": mem_review["interval"]}

    skill_learning = _read_optional_json_object(
        data_dir / SERVER_PREFERENCE_FILES["skillLearning"],
        "skill learning",
    )
    if skill_learning is not None and skill_learning.get("version") == 1:
        if isinstance(skill_learning.get("mode"), str):
            prefs["skillLearning"] = {"mode": skill_learning["mode"]}

    prompt_cache = _read_optional_json_object(
        data_dir / SERVER_PREFERENCE_FILES["promptCacheTtl"],
        "prompt cache ttl",
    )
    if prompt_cache is not None and prompt_cache.get("version") == 1:
        if isinstance(prompt_cache.get("ttl"), str):
            prefs["promptCacheTtl"] = prompt_cache["ttl"]

    browsing_mem = _read_optional_json_object(
        data_dir / SERVER_PREFERENCE_FILES["browsingMemory"],
        "browsing memory",
    )
    if browsing_mem is not None and browsing_mem.get("version") == 1:
        if isinstance(browsing_mem.get("enabled"), bool):
            prefs["browsingMemory"] = {"enabled": browsing_mem["enabled"]}

    claude_setup = _read_optional_json_object(
        data_dir / SERVER_PREFERENCE_FILES["claudeUserSetup"],
        "claude user setup",
    )
    if claude_setup is not None and claude_setup.get("version") == 1:
        if isinstance(claude_setup.get("enabled"), bool):
            prefs["claudeUserSetup"] = claude_setup["enabled"]

    cache_compaction = _read_optional_json_object(
        data_dir / SERVER_PREFERENCE_FILES["cacheExpiryCompaction"],
        "cache expiry compaction",
    )
    if cache_compaction is not None and cache_compaction.get("version") == 1:
        if isinstance(cache_compaction.get("enabled"), bool):
            prefs["cacheExpiryCompaction"] = cache_compaction["enabled"]

    media_credits = _read_optional_json_object(
        data_dir / SERVER_PREFERENCE_FILES["mediaApprovalCredits"],
        "media approval credits",
    )
    if media_credits is not None and media_credits.get("version") == 1:
        merged_media = dict(prefs["mediaApprovalCredits"])
        for bool_key in ("agents", "askWhenBlocked"):
            if isinstance(media_credits.get(bool_key), bool):
                merged_media[bool_key] = media_credits[bool_key]
        if _is_int(media_credits.get("credits")):
            merged_media["credits"] = media_credits["credits"]
        for str_key in ("imageModel", "videoModel"):
            val = media_credits.get(str_key)
            if val is None or isinstance(val, str):
                merged_media[str_key] = val
        prefs["mediaApprovalCredits"] = merged_media

    compaction_by_provider: dict[str, int | None] = {}
    compact_win = _read_optional_json_object(
        data_dir / SERVER_PREFERENCE_FILES["claudeCompactWindow"],
        "claude compact window",
    )
    if (
        compact_win is not None
        and _is_int(compact_win.get("version"))
        and compact_win.get("version") == 1
        and "tokens" in compact_win
        and _is_valid_context_compaction_tokens(compact_win["tokens"])
    ):
        claude_tokens = compact_win["tokens"]
        if claude_tokens != DEFAULT_CONTEXT_COMPACTION_SIZE:
            compaction_by_provider["claude"] = claude_tokens

    compaction_sizes = _read_optional_json_object(
        data_dir / SERVER_PREFERENCE_FILES["contextCompactionSizes"],
        "context compaction sizes",
    )
    if (
        compaction_sizes is not None
        and _is_int(compaction_sizes.get("version"))
        and compaction_sizes.get("version") == 1
        and isinstance(compaction_sizes.get("sizes"), dict)
    ):
        for provider, tokens in compaction_sizes["sizes"].items():
            if (
                provider in CONTEXT_COMPACTION_SIZE_PROVIDER_SET
                and provider != "claude"
                and _is_valid_context_compaction_tokens(tokens)
                and tokens != DEFAULT_CONTEXT_COMPACTION_SIZE
            ):
                compaction_by_provider[provider] = tokens

    prefs["contextCompactionSizes"] = [
        {"provider": provider, "tokens": compaction_by_provider[provider]}
        for provider in sorted(compaction_by_provider)
    ]

    alerts = _read_optional_json_object(
        data_dir / SERVER_PREFERENCE_FILES["machineAlerts"],
        "machine alerts",
    )
    if alerts is not None and alerts.get("version") == 1:
        merged_alerts = dict(prefs["machineAlerts"])
        for num_key in ("diskPercent", "memoryPercent", "cpuPercent"):
            if _is_int(alerts.get(num_key)):
                merged_alerts[num_key] = alerts[num_key]
        merged_alerts["responsibleMemberId"] = None
        prefs["machineAlerts"] = merged_alerts

    visibility = _read_optional_json_object(
        data_dir / SERVER_PREFERENCE_FILES["modelVisibility"],
        "model visibility",
    )
    if visibility is not None and visibility.get("version") == 1:
        providers = visibility.get("providers")
        if isinstance(providers, dict):
            hidden_entries: list[dict[str, Any]] = []
            for provider_name, entry in sorted(
                providers.items(),
                key=lambda pair: str(pair[0]),
            ):
                if not isinstance(entry, dict):
                    continue
                raw_hidden = entry.get("hidden")
                if not isinstance(raw_hidden, list):
                    continue
                ids = sorted({item for item in raw_hidden if isinstance(item, str)})
                if ids:
                    hidden_entries.append({"provider": provider_name, "hidden": ids})
            prefs["modelVisibility"] = hidden_entries

    turn_limits = _read_optional_json_object(
        data_dir / SERVER_PREFERENCE_FILES["turnLimits"],
        "host turn limits",
    )
    if turn_limits is not None and turn_limits.get("version") == 1:
        merged_limits = dict(prefs["turnLimits"])
        for limit_key in ("turnLimit", "agentTaskLimit"):
            val = turn_limits.get(limit_key)
            if val is None or _is_int(val):
                merged_limits[limit_key] = val
        prefs["turnLimits"] = merged_limits

    owner_level, _ = _read_notification_levels_file(data_dir)
    prefs["ownerNotificationLevel"] = owner_level
    return prefs


def read_approval_automation(data_dir: Path) -> tuple[bool, dict[str, bool]]:
    for filename in APPROVAL_AUTOMATION_FILES:
        parsed = _read_optional_json_object(data_dir / filename, filename)
        if parsed is None:
            continue
        version = parsed.get("version")
        if version == 3 and isinstance(parsed.get("defaultAutoApprove"), bool):
            raw_overrides = parsed.get("autoApproveOverrides")
            overrides = (
                {
                    str(k): v
                    for k, v in raw_overrides.items()
                    if isinstance(v, bool)
                }
                if isinstance(raw_overrides, dict)
                else {}
            )
            return parsed["defaultAutoApprove"], overrides
        if version == 2 and isinstance(parsed.get("turbo"), bool):
            if parsed["turbo"]:
                return True, {}
            if isinstance(parsed.get("defaultAutoApprove"), bool):
                raw_overrides = parsed.get("autoApproveOverrides")
                overrides = (
                    {
                        str(k): v
                        for k, v in raw_overrides.items()
                        if isinstance(v, bool)
                    }
                    if isinstance(raw_overrides, dict)
                    else {}
                )
                return parsed["defaultAutoApprove"], overrides
        if version == 1 and isinstance(parsed.get("turbo"), bool):
            if parsed["turbo"]:
                return True, {}
            ids = parsed.get("autoApproveAgentIds")
            if isinstance(ids, list):
                overrides = {
                    str(agent_id): False
                    for agent_id in ids
                    if isinstance(agent_id, str)
                }
                return True, overrides
    return (
        bool(DEFAULT_APPROVAL_AUTOMATION["defaultAutoApprove"]),
        dict(DEFAULT_APPROVAL_AUTOMATION["autoApproveOverrides"]),
    )


def read_sidebar_pins(data_dir: Path) -> SidebarPinsSnapshot:
    empty = SidebarPinsSnapshot(agent_ids=frozenset(), channel_ids=frozenset())
    parsed = _read_optional_json_object(
        data_dir / SIDEBAR_PINS_FILENAME,
        "sidebar pins",
    )
    if parsed is None:
        return empty
    version = parsed.get("version")
    if isinstance(version, bool) or version != 1:
        return empty
    members = parsed.get("members")
    if not isinstance(members, dict):
        return empty
    owner_entry = members.get(OWNER_KEY)
    if not isinstance(owner_entry, dict):
        return empty
    items = owner_entry.get("items")
    if not isinstance(items, list) or not isinstance(owner_entry.get("updatedAt"), str):
        return empty
    pinned_agents: set[str] = set()
    pinned_channels: set[str] = set()
    seen: set[tuple[str, str]] = set()
    for item in items:
        if not isinstance(item, dict) or set(item.keys()) != {"kind", "id"}:
            continue
        kind = item.get("kind")
        item_id = item.get("id")
        if (
            kind not in {"agent", "channel"}
            or not isinstance(item_id, str)
            or not (0 < len(item_id) <= SIDEBAR_IDENTIFIER_LIMIT)
        ):
            continue
        key = (kind, item_id)
        if key in seen:
            continue
        seen.add(key)
        if kind == "agent":
            pinned_agents.add(item_id)
        else:
            pinned_channels.add(item_id)
        if len(seen) >= SIDEBAR_PIN_LIMIT:
            break
    return SidebarPinsSnapshot(
        agent_ids=frozenset(pinned_agents),
        channel_ids=frozenset(pinned_channels),
    )


def is_uuid_v4(value: Any) -> bool:
    return isinstance(value, str) and bool(UUID_V4_PATTERN.match(value))


def sidebar_folder_ancestors(parents: dict[str, str], section_id: str) -> list[str]:
    chain: list[str] = []
    parent_id = parents.get(section_id)
    while parent_id is not None:
        if parent_id in chain or parent_id == section_id:
            break
        chain.insert(0, parent_id)
        parent_id = parents.get(parent_id)
    return chain


def sidebar_folder_tree_order(
    order: Sequence[str],
    parents: dict[str, str],
) -> list[str]:
    present = set(order)
    children: dict[str | None, list[str]] = {}
    for section_id in order:
        parent_id = parents.get(section_id)
        key = parent_id if (parent_id is not None and parent_id in present) else None
        children.setdefault(key, []).append(section_id)

    result: list[str] = []
    visited: set[str] = set()

    def _visit(section_id: str) -> None:
        if section_id in visited:
            return
        visited.add(section_id)
        result.append(section_id)
        for child_id in children.get(section_id, ()):
            _visit(child_id)

    for section_id in children.get(None, ()):
        _visit(section_id)
    for section_id in order:
        _visit(section_id)
    return result


def resolve_sidebar_folder_parents(
    sections: Sequence[dict[str, Any]],
    section_order: Sequence[str],
) -> dict[str, str]:
    known: dict[str, dict[str, Any]] = {}
    for section in sections:
        sec_id = section.get("id")
        if isinstance(sec_id, str) and sec_id and sec_id not in known:
            known[sec_id] = section

    rank = {section_id: idx for idx, section_id in enumerate(section_order)}
    fallback_rank = len(rank) + len(known)
    ordered_sections = sorted(
        known.values(),
        key=lambda sec: rank.get(str(sec["id"]), fallback_rank),
    )

    parents: dict[str, str] = {}
    for section in ordered_sections:
        sec_id = str(section["id"])
        parent_id = section.get("parentId")
        if not isinstance(parent_id, str) or parent_id == sec_id or parent_id not in known:
            continue
        ancestor: str | None = parent_id
        while ancestor is not None and ancestor != sec_id:
            ancestor = parents.get(ancestor)
        if ancestor is None:
            parents[sec_id] = parent_id

    tree_order_input = [sid for sid in section_order if sid in known]
    for sid in known:
        if sid not in rank:
            tree_order_input.append(sid)

    for sec_id in sidebar_folder_tree_order(tree_order_input, parents):
        chain = sidebar_folder_ancestors(parents, sec_id)
        if len(chain) >= SIDEBAR_MAX_FOLDER_DEPTH:
            parents[sec_id] = chain[1]

    return parents


def validate_sidebar_layout_payload(parsed: dict[str, Any]) -> tuple[str, ...]:
    issues: set[str] = set()
    version = parsed.get("version")
    if isinstance(version, bool) or version != 2:
        issues.add("version")

    revision = parsed.get("revision")
    if not _is_int(revision) or revision < 0:
        issues.add("revision")

    raw_sections = parsed.get("sections")
    valid_ids: set[str] = set()
    valid_section_dicts: list[dict[str, Any]] = []
    if not isinstance(raw_sections, list) or len(raw_sections) > SIDEBAR_SECTIONS_LIMIT:
        issues.add("sections")
    else:
        seen_names: set[str] = set()
        for entry in raw_sections:
            if not isinstance(entry, dict):
                issues.add("sections")
                continue
            sid = entry.get("id")
            name = entry.get("name")
            if not isinstance(sid, str) or not sid:
                issues.add("sections")
                continue
            if not is_uuid_v4(sid):
                issues.add("section_ids")
            if (
                not isinstance(name, str)
                or not name
                or name != name.strip()
                or len(name) > SIDEBAR_SECTION_NAME_LIMIT
            ):
                issues.add("sections")
            if sid in valid_ids:
                issues.add("sections")
                continue
            valid_ids.add(sid)
            if isinstance(name, str) and name:
                folded = name.casefold()
                if folded in seen_names:
                    issues.add("sections")
                seen_names.add(folded)
            if "parentId" in entry and not isinstance(entry["parentId"], str):
                issues.add("sections")
            sec_copy: dict[str, Any] = {"id": sid, "name": name if isinstance(name, str) else ""}
            if isinstance(entry.get("parentId"), str):
                sec_copy["parentId"] = entry["parentId"]
            valid_section_dicts.append(sec_copy)

    raw_order = parsed.get("order")
    expected_order = {SIDEBAR_PEOPLE_SECTION_ID, SIDEBAR_UNASSIGNED_SECTION_ID, *valid_ids}
    if (
        not isinstance(raw_order, list)
        or len(raw_order) != len(expected_order)
        or any(not isinstance(item, str) for item in raw_order)
        or set(raw_order) != expected_order
    ):
        issues.add("order")

    if isinstance(raw_sections, list):
        order_strings = (
            [item for item in raw_order if isinstance(item, str)]
            if isinstance(raw_order, list)
            else []
        )
        resolved_parents = resolve_sidebar_folder_parents(valid_section_dicts, order_strings)
        for sec in valid_section_dicts:
            if "parentId" in sec and resolved_parents.get(sec["id"]) != sec["parentId"]:
                issues.add("parent_ids")
        if "order" not in issues and isinstance(raw_order, list):
            if raw_order != sidebar_folder_tree_order(raw_order, resolved_parents):
                issues.add("order")

    raw_assignments = parsed.get("agentAssignments")
    if not isinstance(raw_assignments, dict) or any(
        not isinstance(chat_id, str)
        or len(chat_id) == 0
        or len(chat_id) > SIDEBAR_IDENTIFIER_LIMIT
        or not isinstance(section_id, str)
        or section_id not in valid_ids
        for chat_id, section_id in raw_assignments.items()
    ):
        issues.add("agent_assignments")

    raw_agent_order = parsed.get("agentOrder")
    if (
        not isinstance(raw_agent_order, list)
        or any(
            not isinstance(chat_id, str)
            or len(chat_id) == 0
            or len(chat_id) > SIDEBAR_IDENTIFIER_LIMIT
            for chat_id in raw_agent_order
        )
        or len(set(raw_agent_order)) != len(raw_agent_order)
    ):
        issues.add("agent_order")

    return tuple(sorted(issues))


def read_sidebar_layout(data_dir: Path) -> SidebarLayoutSnapshot:
    parsed = _read_optional_json_object(
        data_dir / SIDEBAR_LAYOUT_FILENAME,
        "sidebar layout",
    )
    if parsed is None:
        return SidebarLayoutSnapshot(
            sections=(),
            section_order=(),
            assignments={},
            agent_order=(),
            issues=(),
        )
    issues = validate_sidebar_layout_payload(parsed)
    version = parsed.get("version")
    if isinstance(version, bool) or version not in (1, 2):
        return SidebarLayoutSnapshot(
            sections=(),
            section_order=(),
            assignments={},
            agent_order=(),
            issues=issues,
        )
    raw_sections = parsed.get("sections")
    raw_order = parsed.get("order")
    raw_assignments = parsed.get("agentAssignments")
    raw_agent_order = parsed.get("agentOrder")
    sections: list[dict[str, Any]] = []
    if isinstance(raw_sections, list):
        for item in raw_sections:
            if not isinstance(item, dict):
                continue
            entry = dict(item)
            if "parentId" in entry and not isinstance(entry["parentId"], str):
                entry.pop("parentId")
            sections.append(entry)
    section_order = (
        tuple(item for item in raw_order if isinstance(item, str))
        if isinstance(raw_order, list)
        else ()
    )
    assignments = (
        {
            str(k): str(v)
            for k, v in raw_assignments.items()
            if isinstance(k, str) and isinstance(v, str)
        }
        if isinstance(raw_assignments, dict)
        else {}
    )
    agent_order = (
        tuple(item for item in raw_agent_order if isinstance(item, str))
        if isinstance(raw_agent_order, list)
        else ()
    )
    return SidebarLayoutSnapshot(
        sections=tuple(sections),
        section_order=section_order,
        assignments=assignments,
        agent_order=agent_order,
        issues=issues,
    )


def read_custom_providers(
    data_dir: Path,
    storage: SafeStorageResolver,
) -> list[dict[str, Any]]:
    parsed = _read_optional_json_object(
        data_dir / CUSTOM_PROVIDERS_FILENAME,
        "custom providers",
    )
    if parsed is None:
        return []
    if parsed.get("version") != 1 or not isinstance(parsed.get("providers"), list):
        raise ExportError(f"custom providers: unexpected schema in {CUSTOM_PROVIDERS_FILENAME}")
    entries: list[dict[str, Any]] = []
    for item in parsed["providers"]:
        if not isinstance(item, dict):
            raise ExportError("custom providers: provider entry must be a JSON object")
        provider_id = item.get("id")
        if not isinstance(provider_id, str) or not provider_id:
            raise ExportError("custom providers: missing provider id")
        raw_secret = item.get("secret")
        api_key: Any = None
        headers: list[Any] = []
        if isinstance(raw_secret, str) and raw_secret:
            decrypted = storage.decrypt_base64(
                raw_secret,
                f"custom provider {provider_id!r}",
            )
            try:
                secret_obj = json.loads(decrypted)
            except json.JSONDecodeError as exc:
                raise VaultError(
                    f"custom provider {provider_id!r}: decrypted secret is not valid JSON"
                ) from exc
            if not isinstance(secret_obj, dict):
                raise VaultError(
                    f"custom provider {provider_id!r}: decrypted secret must be an object"
                )
            api_key = secret_obj.get("apiKey")
            raw_headers = secret_obj.get("headers") or []
            if not isinstance(raw_headers, list):
                raise VaultError(
                    f"custom provider {provider_id!r}: decrypted headers must be an array"
                )
            headers = list(raw_headers)
        needs_api_key = bool(api_key) or bool(headers)
        entry: dict[str, Any] = {
            "id": provider_id,
            "name": item.get("name", ""),
            "baseUrl": item.get("baseUrl", ""),
            "apiKey": api_key,
            "models": copy.deepcopy(item.get("models", [])),
            "headers": headers,
            "needsApiKey": needs_api_key,
        }
        harness = item.get("harness")
        if isinstance(harness, str) and harness and harness != "opencode":
            entry["harness"] = harness
        entries.append(entry)
    return entries


def read_custom_agents(
    data_dir: Path,
    storage: SafeStorageResolver,
) -> list[dict[str, Any]]:
    parsed = _read_optional_json_object(
        data_dir / CUSTOM_AGENTS_FILENAME,
        "custom agents",
    )
    if parsed is None:
        return []
    if parsed.get("version") != 1 or not isinstance(parsed.get("agents"), list):
        raise ExportError(f"custom agents: unexpected schema in {CUSTOM_AGENTS_FILENAME}")
    entries: list[dict[str, Any]] = []
    for item in parsed["agents"]:
        if not isinstance(item, dict):
            raise ExportError("custom agents: agent entry must be a JSON object")
        agent_id = item.get("id")
        if not isinstance(agent_id, str) or not agent_id:
            raise ExportError("custom agents: missing custom agent id")
        raw_secret = item.get("secret")
        env_values: dict[str, str] = {}
        if isinstance(raw_secret, str) and raw_secret:
            decrypted = storage.decrypt_base64(
                raw_secret,
                f"custom agent {agent_id!r}",
            )
            try:
                secret_obj = json.loads(decrypted)
            except json.JSONDecodeError as exc:
                raise VaultError(
                    f"custom agent {agent_id!r}: decrypted secret is not valid JSON"
                ) from exc
            values = secret_obj.get("values") if isinstance(secret_obj, dict) else None
            if isinstance(values, dict):
                env_values = {
                    str(k): str(v) for k, v in sorted(values.items())
                }
        entries.append(
            {
                "id": agent_id,
                "name": item.get("name", ""),
                "command": item.get("command", ""),
                "args": list(item.get("args", [])),
                "envNames": list(item.get("envNames", [])),
                "env": env_values,
            }
        )
    return entries


def _validate_vault_list(record: dict[str, Any], field: str) -> list[dict[str, Any]]:
    items = record.get(field, [])
    if not isinstance(items, list):
        raise VaultError(f"vault: expected {field} list")
    validated: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            raise VaultError(f"vault: {field} entry must be a JSON object")
        validated.append(item)
    return validated


def read_vault_record(
    data_dir: Path,
    storage: SafeStorageResolver,
) -> dict[str, list[dict[str, Any]]]:
    parsed = _read_optional_json_object(data_dir / VAULT_FILENAME, "vault")
    if parsed is None:
        return {"logins": [], "cards": [], "contacts": [], "apiKeys": []}
    if parsed.get("version") != 1 or not isinstance(parsed.get("record"), str):
        raise ExportError(f"vault: unexpected envelope in {VAULT_FILENAME}")
    record_raw = storage.decrypt_base64(parsed["record"], VAULT_FILENAME)
    try:
        record = json.loads(record_raw)
    except json.JSONDecodeError as exc:
        raise VaultError("vault: decrypted record is not valid JSON") from exc
    if not isinstance(record, dict):
        raise VaultError("vault: decrypted record must be a JSON object")
    logins = _validate_vault_list(record, "logins")
    cards = _validate_vault_list(record, "cards")
    contacts = _validate_vault_list(record, "contacts")
    api_keys = _validate_vault_list(record, "apiKeys")
    for item in api_keys:
        name = item.get("name")
        value = item.get("key")
        if not isinstance(name, str) or not isinstance(value, str):
            raise VaultError("vault: apiKey entry must include string name and key")
    return {
        "logins": logins,
        "cards": cards,
        "contacts": contacts,
        "apiKeys": api_keys,
    }


def read_plain_agent_api_keys(data_dir: Path) -> dict[str, dict[str, str]]:
    root = data_dir / AGENT_API_KEYS_DIRNAME
    if not is_regular_directory(root):
        return {}
    result: dict[str, dict[str, str]] = {}
    for agent_dir in sorted(root.iterdir(), key=lambda p: p.name):
        agent_id = agent_dir.name
        if (
            agent_id in RESERVED_AGENT_IDS
            or not AGENT_ID_PATTERN.match(agent_id)
            or not is_regular_directory(agent_dir)
        ):
            continue
        written_names: set[str] = set()
        written_file = agent_dir / WRITTEN_KEYS_FILENAME
        if is_regular_file(written_file):
            written_names = {
                line
                for line in written_file.read_text(encoding="utf-8").splitlines()
                if API_KEY_NAME_PATTERN.match(line)
            }
        agent_keys: dict[str, str] = {}
        for key_file in sorted(agent_dir.iterdir(), key=lambda p: p.name):
            name = key_file.name
            if name in written_names or not API_KEY_NAME_PATTERN.match(name):
                continue
            if not is_regular_file(key_file):
                continue
            value = key_file.read_text(encoding="utf-8").strip()
            if value:
                agent_keys[name] = value
        if agent_keys:
            result[agent_id] = agent_keys
    return result


def read_mcp_access(data_dir: Path) -> dict[str, frozenset[str] | None]:
    parsed = _read_optional_json_object(
        data_dir / MCP_ACCESS_FILENAME,
        "mcp access",
    )
    if parsed is None:
        return {}
    version = parsed.get("version")
    revision = parsed.get("revision")
    raw_servers = parsed.get("servers")
    if (
        not _is_int(version)
        or version != 1
        or not _is_int(revision)
        or revision < 0
        or not isinstance(raw_servers, dict)
        or len(raw_servers) > MCP_ACCESS_SERVER_LIMIT
    ):
        raise ExportError(f"mcp access: unexpected schema in {MCP_ACCESS_FILENAME}")

    result: dict[str, frozenset[str] | None] = {}
    for server_id, entry in raw_servers.items():
        if not isinstance(server_id, str) or not server_id:
            raise ExportError(f"mcp access: invalid server id in {MCP_ACCESS_FILENAME}")
        if not isinstance(entry, dict) or set(entry.keys()) != {"agents", "everyone", "roles"}:
            raise ExportError(
                f"mcp access: unexpected entry schema for {server_id!r} in {MCP_ACCESS_FILENAME}"
            )
        everyone = entry["everyone"]
        if not isinstance(everyone, str) or everyone not in MCP_ACCESS_LEVELS:
            raise ExportError(
                f"mcp access: invalid everyone level for {server_id!r} in {MCP_ACCESS_FILENAME}"
            )
        roles = entry["roles"]
        if not isinstance(roles, dict) or len(roles) > MCP_ACCESS_ROLE_LIMIT:
            raise ExportError(
                f"mcp access: invalid roles map for {server_id!r} in {MCP_ACCESS_FILENAME}"
            )
        for role_id, level in roles.items():
            if (
                not isinstance(role_id, str)
                or not role_id
                or not isinstance(level, str)
                or level not in MCP_ACCESS_LEVELS
            ):
                raise ExportError(
                    f"mcp access: invalid role entry for {server_id!r} in {MCP_ACCESS_FILENAME}"
                )
        raw_agents = entry["agents"]
        if raw_agents is None:
            result[server_id] = None
            continue
        if (
            not isinstance(raw_agents, list)
            or len(raw_agents) > MCP_ACCESS_AGENT_LIMIT
            or any(not isinstance(agent_id, str) or not agent_id for agent_id in raw_agents)
        ):
            raise ExportError(
                f"mcp access: invalid agents list for {server_id!r} in {MCP_ACCESS_FILENAME}"
            )
        result[server_id] = frozenset(raw_agents)
    return result


def read_files_snapshot(
    data_dir: Path,
    storage: SafeStorageResolver,
) -> OpenBotFilesSnapshot:
    if not is_regular_directory(data_dir):
        raise ExportError(f"OpenBot data directory not found: {data_dir}")
    server_preferences = read_server_preferences(data_dir)
    default_auto_approve, auto_approve_overrides = read_approval_automation(data_dir)
    sidebar_pins = read_sidebar_pins(data_dir)
    _, agent_notification_levels = _read_notification_levels_file(data_dir)
    layout = read_sidebar_layout(data_dir)
    custom_providers = read_custom_providers(data_dir, storage)
    custom_agents = read_custom_agents(data_dir, storage)
    vault_record = read_vault_record(data_dir, storage)
    plain_agent_api_keys = read_plain_agent_api_keys(data_dir)
    mcp_server_agents = read_mcp_access(data_dir)
    return OpenBotFilesSnapshot(
        server_preferences=server_preferences,
        default_auto_approve=default_auto_approve,
        auto_approve_overrides=auto_approve_overrides,
        pinned_agent_ids=sidebar_pins.agent_ids,
        agent_notification_levels=agent_notification_levels,
        sidebar_sections=layout.sections,
        sidebar_agent_assignments=layout.assignments,
        sidebar_agent_order=layout.agent_order,
        custom_providers=tuple(custom_providers),
        custom_agents=tuple(custom_agents),
        vault_logins=tuple(vault_record["logins"]),
        vault_cards=tuple(vault_record["cards"]),
        vault_contacts=tuple(vault_record["contacts"]),
        vault_api_keys=tuple(vault_record["apiKeys"]),
        plain_agent_api_keys=plain_agent_api_keys,
        mcp_server_agents=mcp_server_agents,
        sidebar_section_order=layout.section_order,
        sidebar_layout_issues=layout.issues,
        pinned_channel_ids=sidebar_pins.channel_ids,
    )
