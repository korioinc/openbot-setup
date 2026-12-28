from __future__ import annotations

import copy
import json
import unicodedata
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .constants import (
    AGENT_API_KEYS_DIRNAME,
    AGENT_NOTIFICATION_LEVELS_FILENAME,
    API_KEY_NAME_PATTERN,
    APPROVAL_AUTOMATION_FILES,
    CONTEXT_COMPACTION_SIZE_PROVIDERS,
    CUSTOM_AGENTS_FILENAME,
    CUSTOM_PROVIDERS_FILENAME,
    DEFAULT_CONTEXT_COMPACTION_SIZE,
    DEFAULT_MCP_ACCESS_EVERYONE,
    MCP_ACCESS_FILENAME,
    MCP_ACCESS_LEVELS,
    OWNER_KEY,
    RESERVED_AGENT_IDS,
    SERVER_PREFERENCE_FILES,
    SIDEBAR_LAYOUT_FILENAME,
    SIDEBAR_PEOPLE_SECTION_ID,
    SIDEBAR_PINS_FILENAME,
    SIDEBAR_UNASSIGNED_SECTION_ID,
    VAULT_FILENAME,
    WRITTEN_KEYS_FILENAME,
)
from .domain import (
    DesiredState,
    agent_memory_app_server_id,
    desired_agent_memory_source,
    is_reserved_agent_memory_app_server_id,
)
from .filesystem import (
    ensure_directory,
    is_regular_directory,
    is_regular_file,
    read_json_file,
    write_bytes_atomic,
)
from .local_state import normalize_custom_agent, normalize_custom_provider
from .openbot_files import (
    is_uuid_v4,
    read_approval_automation,
    read_custom_agents,
    read_custom_providers,
    read_vault_record,
    sidebar_folder_tree_order,
    validate_sidebar_layout_payload,
)
from .safe_storage import SafeStorageResolver


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _read_existing_dict(path: Path, label: str) -> dict[str, Any] | None:
    if not path.exists() and not path.is_symlink():
        return None
    parsed = read_json_file(path, label)
    return parsed if isinstance(parsed, dict) else None


def _write_json_if_changed(
    path: Path,
    payload_obj: Any,
    *,
    mode: int | None = None,
    owner: tuple[int, int] | None = None,
) -> None:
    encoded = (json.dumps(payload_obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if is_regular_file(path):
        try:
            if path.read_bytes() == encoded:
                return
        except OSError:
            pass
    write_bytes_atomic(path, encoded, mode=mode, owner=owner)


def _write_server_preferences(
    data_dir: Path,
    server: dict[str, Any],
    *,
    owner: tuple[int, int] | None = None,
) -> None:
    _write_json_if_changed(
        data_dir / SERVER_PREFERENCE_FILES["timezone"],
        {"version": 1, "timezone": server.get("timezone")},
        owner=owner,
    )
    _write_json_if_changed(
        data_dir / SERVER_PREFERENCE_FILES["personality"],
        {"version": 1, "responseStyle": server["personality"]["responseStyle"]},
        owner=owner,
    )
    _write_json_if_changed(
        data_dir / SERVER_PREFERENCE_FILES["busyMessageMode"],
        {"version": 1, "mode": server["busyMessageMode"]["mode"]},
        owner=owner,
    )
    _write_json_if_changed(
        data_dir / SERVER_PREFERENCE_FILES["agentDefaults"],
        {"version": 1, **copy.deepcopy(server["agentDefaults"])},
        owner=owner,
    )
    _write_json_if_changed(
        data_dir / SERVER_PREFERENCE_FILES["memoryLimit"],
        {"version": 1, "limit": server["memoryLimit"]["limit"]},
        owner=owner,
    )
    _write_json_if_changed(
        data_dir / SERVER_PREFERENCE_FILES["skillLimit"],
        {"version": 1, "limit": server["skillLimit"]["limit"]},
        owner=owner,
    )
    _write_json_if_changed(
        data_dir / SERVER_PREFERENCE_FILES["memoryReview"],
        {"version": 1, "interval": server["memoryReview"]["interval"]},
        owner=owner,
    )
    _write_json_if_changed(
        data_dir / SERVER_PREFERENCE_FILES["skillLearning"],
        {"version": 1, "mode": server["skillLearning"]["mode"]},
        owner=owner,
    )
    _write_json_if_changed(
        data_dir / SERVER_PREFERENCE_FILES["promptCacheTtl"],
        {"version": 1, "ttl": server["promptCacheTtl"]},
        owner=owner,
    )
    _write_json_if_changed(
        data_dir / SERVER_PREFERENCE_FILES["browsingMemory"],
        {"version": 1, "enabled": server["browsingMemory"]["enabled"]},
        owner=owner,
    )
    _write_json_if_changed(
        data_dir / SERVER_PREFERENCE_FILES["claudeUserSetup"],
        {"version": 1, "enabled": server["claudeUserSetup"]},
        owner=owner,
    )
    _write_json_if_changed(
        data_dir / SERVER_PREFERENCE_FILES["cacheExpiryCompaction"],
        {"version": 1, "enabled": server["cacheExpiryCompaction"]},
        owner=owner,
    )
    _write_json_if_changed(
        data_dir / SERVER_PREFERENCE_FILES["mediaApprovalCredits"],
        {"version": 1, **copy.deepcopy(server["mediaApprovalCredits"])},
        owner=owner,
    )
    compaction_by_provider = {
        str(item["provider"]): item["tokens"]
        for item in server.get("contextCompactionSizes", [])
        if isinstance(item, dict)
        and isinstance(item.get("provider"), str)
        and "tokens" in item
    }
    _write_json_if_changed(
        data_dir / SERVER_PREFERENCE_FILES["claudeCompactWindow"],
        {
            "version": 1,
            "tokens": compaction_by_provider.get("claude", DEFAULT_CONTEXT_COMPACTION_SIZE),
        },
        owner=owner,
    )
    non_claude_compaction_sizes = {
        provider: compaction_by_provider[provider]
        for provider in CONTEXT_COMPACTION_SIZE_PROVIDERS
        if provider != "claude"
        and provider in compaction_by_provider
        and compaction_by_provider[provider] != DEFAULT_CONTEXT_COMPACTION_SIZE
    }
    _write_json_if_changed(
        data_dir / SERVER_PREFERENCE_FILES["contextCompactionSizes"],
        {"version": 1, "sizes": non_claude_compaction_sizes},
        owner=owner,
    )
    _write_json_if_changed(
        data_dir / SERVER_PREFERENCE_FILES["machineAlerts"],
        {"version": 1, **copy.deepcopy(server["machineAlerts"])},
        owner=owner,
    )
    providers_map = {
        str(item["provider"]): {"hidden": sorted({str(m) for m in item["hidden"]})}
        for item in sorted(
            (
                entry
                for entry in server.get("modelVisibility", [])
                if isinstance(entry, dict) and entry.get("hidden")
            ),
            key=lambda entry: str(entry["provider"]),
        )
    }
    _write_json_if_changed(
        data_dir / SERVER_PREFERENCE_FILES["modelVisibility"],
        {"version": 1, "providers": providers_map},
        owner=owner,
    )
    _write_json_if_changed(
        data_dir / SERVER_PREFERENCE_FILES["turnLimits"],
        {"version": 1, **copy.deepcopy(server["turnLimits"])},
        owner=owner,
    )


def _write_notification_levels(
    data_dir: Path,
    desired: DesiredState,
    agent_ids: dict[str, str],
    *,
    owner: tuple[int, int] | None = None,
) -> None:
    path = data_dir / AGENT_NOTIFICATION_LEVELS_FILENAME
    existing = _read_existing_dict(path, AGENT_NOTIFICATION_LEVELS_FILENAME)
    members = copy.deepcopy(existing.get("members")) if existing and isinstance(existing.get("members"), dict) else {}
    agents_map: dict[str, str] = {}
    existing_owner = members.get(OWNER_KEY)
    existing_agents = existing_owner.get("agents") if isinstance(existing_owner, dict) else None
    if isinstance(existing_agents, dict):
        for reserved_id, level in existing_agents.items():
            if reserved_id in RESERVED_AGENT_IDS and isinstance(level, str) and level:
                agents_map[str(reserved_id)] = level
    for agent in desired.agents:
        level = agent.get("preferences", {}).get("notificationLevel")
        if isinstance(level, str) and level:
            agents_map[agent_ids[str(agent["key"])]] = level
    members[OWNER_KEY] = {
        "server": desired.server.get("ownerNotificationLevel"),
        "agents": agents_map,
    }
    _write_json_if_changed(path, {"version": 2, "members": members}, owner=owner)


def _write_approval_automation(
    data_dir: Path,
    desired: DesiredState,
    agent_ids: dict[str, str],
    *,
    owner: tuple[int, int] | None = None,
) -> None:
    auto_values = [
        bool(agent.get("preferences", {}).get("autoApprove", True))
        for agent in desired.agents
    ]
    if auto_values:
        true_count = sum(1 for v in auto_values if v)
        default_auto = true_count >= len(auto_values) - true_count
    else:
        default_auto = True
    overrides = {
        agent_ids[str(agent["key"])]: bool(agent.get("preferences", {}).get("autoApprove", True))
        for agent in desired.agents
        if bool(agent.get("preferences", {}).get("autoApprove", True)) != default_auto
    }
    _, existing_overrides = read_approval_automation(data_dir)
    for reserved_id, reserved_auto in sorted(existing_overrides.items()):
        if reserved_id in RESERVED_AGENT_IDS and reserved_auto != default_auto:
            overrides[reserved_id] = reserved_auto
    _write_json_if_changed(
        data_dir / APPROVAL_AUTOMATION_FILES[0],
        {
            "version": 3,
            "defaultAutoApprove": default_auto,
            "autoApproveOverrides": overrides,
        },
        owner=owner,
    )


def _write_sidebar_pins(
    data_dir: Path,
    desired: DesiredState,
    agent_ids: dict[str, str],
    channel_ids: dict[str, str],
    *,
    owner: tuple[int, int] | None = None,
) -> None:
    path = data_dir / SIDEBAR_PINS_FILENAME
    existing = _read_existing_dict(path, SIDEBAR_PINS_FILENAME)
    existing_valid_version = (
        existing is not None
        and not isinstance(existing.get("version"), bool)
        and existing.get("version") == 1
    )
    members = (
        copy.deepcopy(existing.get("members"))
        if existing and isinstance(existing.get("members"), dict)
        else {}
    )
    existing_owner = (
        members.get(OWNER_KEY) if isinstance(members.get(OWNER_KEY), dict) else {}
    )
    raw_existing_items = (
        existing_owner.get("items")
        if isinstance(existing_owner.get("items"), list)
        else []
    )
    desired_by_kind = {
        "agent": [
            agent_ids[str(agent["key"])]
            for agent in sorted(desired.agents, key=lambda item: str(item["key"]))
            if agent.get("preferences", {}).get("pinned")
        ],
        "channel": [
            channel_ids[str(channel["key"])]
            for channel in sorted(desired.channels, key=lambda item: str(item["key"]))
            if channel.get("pinned")
        ],
    }
    desired_sets = {kind: set(ids) for kind, ids in desired_by_kind.items()}

    new_items: list[dict[str, Any]] = []
    seen_managed: set[tuple[str, str]] = set()
    for item in raw_existing_items:
        if not isinstance(item, dict):
            continue
        kind = item.get("kind")
        if kind in desired_sets:
            item_id = item.get("id")
            if (
                isinstance(item_id, str)
                and item_id in desired_sets[kind]
                and (kind, item_id) not in seen_managed
            ):
                seen_managed.add((kind, item_id))
                new_items.append({"kind": kind, "id": item_id})
        else:
            new_items.append(copy.deepcopy(item))

    for kind in ("agent", "channel"):
        for item_id in desired_by_kind[kind]:
            pin_key = (kind, item_id)
            if pin_key not in seen_managed:
                seen_managed.add(pin_key)
                new_items.append({"kind": kind, "id": item_id})

    if existing is None and not new_items:
        return

    if (
        existing_valid_version
        and isinstance(existing_owner.get("updatedAt"), str)
        and bool(existing_owner.get("updatedAt"))
        and existing_owner.get("items") == new_items
    ):
        return

    members[OWNER_KEY] = {
        "items": new_items,
        "updatedAt": _utc_now_iso(),
    }
    _write_json_if_changed(path, {"version": 1, "members": members}, mode=0o600, owner=owner)


def _write_sidebar_layout(
    data_dir: Path,
    desired: DesiredState,
    agent_ids: dict[str, str],
    channel_ids: dict[str, str],
    *,
    owner: tuple[int, int] | None = None,
) -> None:
    path = data_dir / SIDEBAR_LAYOUT_FILENAME
    existing = _read_existing_dict(path, SIDEBAR_LAYOUT_FILENAME)
    existing_valid = existing is not None and not validate_sidebar_layout_payload(existing)
    prev_revision = 0
    if existing is not None:
        raw_rev = existing.get("revision")
        if isinstance(raw_rev, int) and not isinstance(raw_rev, bool) and raw_rev >= 0:
            prev_revision = raw_rev

    existing_section_ids_by_folded_name: dict[str, str] = {}
    if existing is not None and isinstance(existing.get("sections"), list):
        for sec in existing["sections"]:
            if not isinstance(sec, dict):
                continue
            raw_id = sec.get("id")
            raw_name = sec.get("name")
            if is_uuid_v4(raw_id) and isinstance(raw_name, str) and raw_name:
                folded = unicodedata.normalize("NFC", raw_name).casefold()
                existing_section_ids_by_folded_name.setdefault(folded, raw_id)

    desired_sections = sorted(
        (
            sec
            for sec in desired.settings.get("sidebarSections", [])
            if isinstance(sec, dict)
        ),
        key=lambda sec: unicodedata.normalize("NFC", str(sec["name"])),
    )

    section_id_by_name: dict[str, str] = {}
    used_section_ids: set[str] = set()
    for raw_section in desired_sections:
        sec_name = unicodedata.normalize("NFC", str(raw_section["name"]))
        candidate_id = existing_section_ids_by_folded_name.get(sec_name.casefold())
        if candidate_id is None or candidate_id in used_section_ids:
            candidate_id = str(uuid.uuid4())
            while candidate_id in used_section_ids:
                candidate_id = str(uuid.uuid4())
        used_section_ids.add(candidate_id)
        section_id_by_name[sec_name] = candidate_id

    sections_out: list[dict[str, str]] = []
    parent_by_id: dict[str, str] = {}
    assignments_out: dict[str, str] = {}
    for raw_section in desired_sections:
        sec_name = unicodedata.normalize("NFC", str(raw_section["name"]))
        sec_id = section_id_by_name[sec_name]
        entry: dict[str, str] = {"id": sec_id, "name": sec_name}
        raw_parent = raw_section.get("parent")
        if isinstance(raw_parent, str) and raw_parent:
            parent_name = unicodedata.normalize("NFC", raw_parent)
            parent_id = section_id_by_name[parent_name]
            entry["parentId"] = parent_id
            parent_by_id[sec_id] = parent_id
        sections_out.append(entry)
        for ak in raw_section.get("agentKeys", []):
            assignments_out[agent_ids[str(ak)]] = sec_id
        for ck in raw_section.get("channelKeys", []):
            assignments_out[channel_ids[str(ck)]] = sec_id

    expected_order_ids = {
        SIDEBAR_PEOPLE_SECTION_ID,
        SIDEBAR_UNASSIGNED_SECTION_ID,
        *section_id_by_name.values(),
    }
    surviving_order: list[str] = []
    seen_order: set[str] = set()
    if existing is not None and isinstance(existing.get("order"), list):
        for raw_id in existing["order"]:
            if (
                isinstance(raw_id, str)
                and raw_id in expected_order_ids
                and raw_id not in seen_order
            ):
                seen_order.add(raw_id)
                surviving_order.append(raw_id)

    missing_builtins = [
        builtin_id
        for builtin_id in (SIDEBAR_PEOPLE_SECTION_ID, SIDEBAR_UNASSIGNED_SECTION_ID)
        if builtin_id not in seen_order
    ]
    new_section_ids = [
        sec["id"]
        for sec in sections_out
        if sec["id"] not in seen_order
    ]
    order_out = sidebar_folder_tree_order(
        [*missing_builtins, *surviving_order, *new_section_ids],
        parent_by_id,
    )

    valid_chat_ids = set(agent_ids.values()) | set(channel_ids.values())
    agent_order_out: list[str] = []
    seen_chat_ids: set[str] = set()
    if existing is not None and isinstance(existing.get("agentOrder"), list):
        for raw_chat_id in existing["agentOrder"]:
            if (
                isinstance(raw_chat_id, str)
                and raw_chat_id in valid_chat_ids
                and raw_chat_id not in seen_chat_ids
            ):
                seen_chat_ids.add(raw_chat_id)
                agent_order_out.append(raw_chat_id)

    if existing is None and not sections_out:
        return

    if (
        existing_valid
        and existing is not None
        and {
            sec["id"]: sec
            for sec in existing["sections"]
            if isinstance(sec, dict) and isinstance(sec.get("id"), str)
        }
        == {sec["id"]: sec for sec in sections_out}
        and existing.get("order") == order_out
        and existing.get("agentAssignments") == assignments_out
        and existing.get("agentOrder") == agent_order_out
    ):
        return

    _write_json_if_changed(
        path,
        {
            "version": 2,
            "revision": prev_revision + 1,
            "sections": sections_out,
            "order": order_out,
            "agentAssignments": assignments_out,
            "agentOrder": agent_order_out,
        },
        mode=0o600,
        owner=owner,
    )


def _write_custom_providers(
    data_dir: Path,
    desired: DesiredState,
    storage: SafeStorageResolver,
    *,
    owner: tuple[int, int] | None = None,
) -> None:
    path = data_dir / CUSTOM_PROVIDERS_FILENAME
    existing = _read_existing_dict(path, CUSTOM_PROVIDERS_FILENAME)
    desired_providers = desired.settings.get("customProviders", [])
    if existing is None and not desired_providers:
        return
    if existing is not None:
        current_normalized = [
            normalize_custom_provider(p)
            for p in read_custom_providers(data_dir, storage)
        ]
        desired_normalized = [
            normalize_custom_provider(p)
            for p in desired_providers
            if isinstance(p, dict)
        ]
        if current_normalized == desired_normalized:
            return
    providers_out: list[dict[str, Any]] = []
    for item in desired_providers:
        provider_id = str(item["id"])
        api_key = item.get("apiKey")
        headers = copy.deepcopy(list(item.get("headers") or []))
        entry: dict[str, Any] = {
            "id": provider_id,
            "name": str(item.get("name", "")),
            "baseUrl": str(item.get("baseUrl", "")),
            "models": copy.deepcopy(list(item.get("models", []))),
        }
        harness = item.get("harness")
        if isinstance(harness, str) and harness:
            entry["harness"] = harness
        if api_key or headers:
            secret_payload = json.dumps(
                {"apiKey": api_key, "headers": headers},
                ensure_ascii=False,
            )
            entry["secret"] = storage.encrypt_base64(
                secret_payload,
                f"custom provider {provider_id!r}",
            )
        providers_out.append(entry)
    _write_json_if_changed(
        path,
        {"version": 1, "providers": providers_out},
        mode=0o600,
        owner=owner,
    )


def _write_custom_agents(
    data_dir: Path,
    desired: DesiredState,
    storage: SafeStorageResolver,
    *,
    owner: tuple[int, int] | None = None,
) -> None:
    path = data_dir / CUSTOM_AGENTS_FILENAME
    existing = _read_existing_dict(path, CUSTOM_AGENTS_FILENAME)
    desired_agents = desired.settings.get("customAgents", [])
    if existing is None and not desired_agents:
        return
    if existing is not None:
        current_normalized = [
            normalize_custom_agent(a)
            for a in read_custom_agents(data_dir, storage)
        ]
        desired_normalized = [
            normalize_custom_agent(a)
            for a in desired_agents
            if isinstance(a, dict)
        ]
        if current_normalized == desired_normalized:
            return
    agents_out: list[dict[str, Any]] = []
    for item in desired_agents:
        agent_id = str(item["id"])
        raw_env = item.get("env") or {}
        entry: dict[str, Any] = {
            "id": agent_id,
            "name": str(item.get("name", "")),
            "command": str(item.get("command", "")),
            "args": [str(a) for a in item.get("args", [])],
            "envNames": [str(n) for n in item.get("envNames", [])],
        }
        if raw_env:
            entry["secret"] = storage.encrypt_base64(
                json.dumps(
                    {"values": {str(k): str(v) for k, v in sorted(raw_env.items())}},
                    ensure_ascii=False,
                ),
                f"custom agent {agent_id!r}",
            )
        agents_out.append(entry)
    _write_json_if_changed(
        path,
        {"version": 1, "agents": agents_out},
        mode=0o600,
        owner=owner,
    )


def _remap_desired_vault_items(
    items: list[dict[str, Any]],
    agent_ids: dict[str, str],
) -> list[dict[str, Any]]:
    remapped: list[dict[str, Any]] = []
    for item in items:
        copied = copy.deepcopy(item)
        if isinstance(copied.get("agents"), list):
            copied["agents"] = [
                agent_ids[str(ak)]
                for ak in copied["agents"]
                if isinstance(ak, str) and ak in agent_ids
            ]
        remapped.append(copied)
    return remapped


def _cleanup_stale_plain_api_keys(
    data_dir: Path,
    desired_key_names: set[str],
) -> None:
    root = data_dir / AGENT_API_KEYS_DIRNAME
    if not is_regular_directory(root):
        return
    for agent_dir in root.iterdir():
        if (
            agent_dir.name in RESERVED_AGENT_IDS
            or agent_dir.name == ".vault"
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
        for key_file in agent_dir.iterdir():
            name = key_file.name
            if name in written_names or not API_KEY_NAME_PATTERN.match(name):
                continue
            if not is_regular_file(key_file):
                continue
            if name not in desired_key_names:
                key_file.unlink(missing_ok=True)


def _write_vault(
    data_dir: Path,
    desired: DesiredState,
    agent_ids: dict[str, str],
    storage: SafeStorageResolver,
    *,
    owner: tuple[int, int] | None = None,
) -> None:
    vault_path = data_dir / VAULT_FILENAME
    existing_vault = read_vault_record(data_dir, storage)
    existing_api_by_name = {
        str(item["name"]): item
        for item in existing_vault.get("apiKeys", [])
        if isinstance(item, dict) and isinstance(item.get("name"), str)
    }

    scoped_agents_by_key: dict[str, list[str]] = {}
    for agent in sorted(desired.agents, key=lambda item: str(item["key"])):
        agent_id = agent_ids[str(agent["key"])]
        for key_name in agent.get("preferences", {}).get("apiKeyNames", []):
            bucket = scoped_agents_by_key.setdefault(str(key_name), [])
            if agent_id not in bucket:
                bucket.append(agent_id)

    desired_api_keys = desired.vault.get("api_keys", {})
    api_keys_out: list[dict[str, Any]] = []
    for name in sorted(desired_api_keys.keys()):
        prev = existing_api_by_name.get(name)
        entry: dict[str, Any] = {
            "id": str(prev["id"]) if prev and isinstance(prev.get("id"), str) else str(uuid.uuid4()),
            "name": name,
            "key": str(desired_api_keys[name]),
            "notes": str(prev.get("notes", "")) if prev else "",
        }
        if prev and isinstance(prev.get("addedBy"), str):
            entry["addedBy"] = prev["addedBy"]
        entry["agents"] = list(scoped_agents_by_key.get(name, []))
        api_keys_out.append(entry)

    record = {
        "logins": _remap_desired_vault_items(list(desired.vault.get("logins", [])), agent_ids),
        "cards": _remap_desired_vault_items(list(desired.vault.get("cards", [])), agent_ids),
        "contacts": _remap_desired_vault_items(list(desired.vault.get("contact_info", [])), agent_ids),
        "apiKeys": api_keys_out,
    }

    _cleanup_stale_plain_api_keys(data_dir, set(desired_api_keys.keys()))

    existing_raw = _read_existing_dict(vault_path, VAULT_FILENAME)
    if existing_raw is None and not (
        record["logins"] or record["cards"] or record["contacts"] or record["apiKeys"]
    ):
        return

    if existing_raw is not None and existing_vault == record:
        return

    encrypted = storage.encrypt_base64(
        json.dumps(record, ensure_ascii=False),
        VAULT_FILENAME,
    )
    _write_json_if_changed(
        vault_path,
        {"version": 1, "record": encrypted},
        mode=0o600,
        owner=owner,
    )


def _preserved_mcp_access_policy(
    prev_servers: dict[str, Any],
    server_id: str,
) -> tuple[str, dict[str, str]]:
    prev_entry = prev_servers.get(server_id)
    everyone = DEFAULT_MCP_ACCESS_EVERYONE
    roles: dict[str, str] = {}
    if isinstance(prev_entry, dict):
        raw_everyone = prev_entry.get("everyone")
        if isinstance(raw_everyone, str) and raw_everyone in MCP_ACCESS_LEVELS:
            everyone = raw_everyone
        raw_roles = prev_entry.get("roles")
        if isinstance(raw_roles, dict):
            roles = {
                str(role_id): str(level)
                for role_id, level in raw_roles.items()
                if isinstance(role_id, str)
                and role_id
                and isinstance(level, str)
                and level in MCP_ACCESS_LEVELS
            }
    return everyone, roles


def _write_mcp_access(
    data_dir: Path,
    desired: DesiredState,
    agent_ids: dict[str, str],
    mcp_ids: dict[str, str],
    *,
    owner: tuple[int, int] | None = None,
) -> None:
    path = data_dir / MCP_ACCESS_FILENAME
    existing = _read_existing_dict(path, MCP_ACCESS_FILENAME)
    prev_revision = 0
    prev_servers: dict[str, Any] = {}
    member_servers_limited = False
    existing_valid = False
    if (
        existing is not None
        and not isinstance(existing.get("version"), bool)
        and existing.get("version") == 1
    ):
        raw_rev = existing.get("revision")
        if isinstance(raw_rev, int) and not isinstance(raw_rev, bool) and raw_rev >= 0:
            prev_revision = raw_rev
            raw_servers = existing.get("servers")
            if isinstance(raw_servers, dict):
                prev_servers = raw_servers
                existing_valid = set(existing.keys()) <= {
                    "version",
                    "revision",
                    "servers",
                    "memberServersLimited",
                }
        member_servers_limited = existing.get("memberServersLimited") is True

    agents_by_mcp_name: dict[str, list[str]] = {}
    for agent in sorted(desired.agents, key=lambda item: str(item["key"])):
        agent_id = agent_ids[str(agent["key"])]
        for raw_name in agent.get("mcpServers", []):
            if not isinstance(raw_name, str) or not raw_name:
                continue
            nfc_name = unicodedata.normalize("NFC", raw_name)
            agent_list = agents_by_mcp_name.setdefault(nfc_name, [])
            if agent_id not in agent_list:
                agent_list.append(agent_id)

    servers_out: dict[str, dict[str, Any]] = {}
    for server in desired.mcp:
        nfc_name = unicodedata.normalize("NFC", str(server["name"]))
        server_id = mcp_ids[nfc_name]
        everyone, roles = _preserved_mcp_access_policy(prev_servers, server_id)

        allow_all = bool(server.get("allowAllAgents", False))
        agents_val: list[str] | None = (
            None if allow_all else list(agents_by_mcp_name.get(nfc_name, []))
        )
        if agents_val is None and everyone == DEFAULT_MCP_ACCESS_EVERYONE and not roles:
            continue
        servers_out[server_id] = {
            "agents": agents_val,
            "everyone": everyone,
            "roles": roles,
        }

    for agent in sorted(desired.agents, key=lambda item: str(item["key"])):
        memory_source = desired_agent_memory_source(agent.get("preferences"))
        if memory_source is None:
            continue
        server_id = agent_memory_app_server_id(
            str(memory_source["app"]),
            agent_ids[str(agent["key"])],
        )
        everyone, roles = _preserved_mcp_access_policy(prev_servers, server_id)
        servers_out[server_id] = {
            "agents": [],
            "everyone": everyone,
            "roles": roles,
        }

    for server_id, prev_entry in sorted(prev_servers.items()):
        if not isinstance(server_id, str) or server_id in servers_out:
            continue
        if not is_reserved_agent_memory_app_server_id(server_id):
            continue
        if isinstance(prev_entry, dict):
            servers_out[server_id] = copy.deepcopy(prev_entry)

    if existing is None and not servers_out:
        return

    if (
        existing_valid
        and existing is not None
        and existing.get("servers") == servers_out
        and (existing.get("memberServersLimited") is True) == member_servers_limited
    ):
        return

    payload: dict[str, Any] = {
        "version": 1,
        "revision": prev_revision + 1,
        "servers": servers_out,
    }
    if member_servers_limited:
        payload["memberServersLimited"] = True
    _write_json_if_changed(path, payload, mode=0o600, owner=owner)


def apply_files_changes(
    data_dir: Path,
    desired: DesiredState,
    agent_ids: dict[str, str],
    channel_ids: dict[str, str],
    mcp_ids: dict[str, str],
    storage: SafeStorageResolver,
    *,
    owner: tuple[int, int] | None = None,
) -> None:
    ensure_directory(data_dir, owner=owner)
    _write_server_preferences(data_dir, desired.server, owner=owner)
    _write_notification_levels(data_dir, desired, agent_ids, owner=owner)
    _write_approval_automation(data_dir, desired, agent_ids, owner=owner)
    _write_sidebar_pins(data_dir, desired, agent_ids, channel_ids, owner=owner)
    _write_sidebar_layout(data_dir, desired, agent_ids, channel_ids, owner=owner)
    _write_custom_providers(data_dir, desired, storage, owner=owner)
    _write_custom_agents(data_dir, desired, storage, owner=owner)
    _write_vault(data_dir, desired, agent_ids, storage, owner=owner)
    _write_mcp_access(data_dir, desired, agent_ids, mcp_ids, owner=owner)