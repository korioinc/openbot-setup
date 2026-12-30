from __future__ import annotations

import copy
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .constants import (
    AGENT_IMPORT_KEY_PATTERN,
    MAX_AGENT_KEY_LENGTH,
    MAX_API_KEY_NAMES,
    MAX_CHANNELS,
    MAX_WORKFLOWS,
    RESERVED_AGENT_IDS,
)
from .domain import (
    ResourceBinding,
    WebhookRoutineBinding,
    extract_agent_memory_source_from_db,
    is_managed_routine,
    is_valid_agent_key,
    is_webhook_routine,
    normalize_channel_assignment_limit,
    normalize_channel_parallel_limit,
    normalize_channel_retry_rule,
    resolve_agent_runtime_defaults,
)
from .errors import ExportError, OpenBotSetupError
from .formatting import (
    canonical_agent_metadata,
    canonical_agent_preferences,
    canonical_channel,
    canonical_mcp_server,
    canonical_settings,
    canonical_vault,
    canonical_workflow,
)
from .openbot_db import OpenBotDatabaseSnapshot
from .openbot_files import OpenBotFilesSnapshot, resolve_sidebar_folder_parents
from .instructions import read_workspace_instructions
from .skill_ignore import SkillIgnoreMatcher
from .skills import classify_workspace_skills, resolve_shared_skill_updates


@dataclass(frozen=True)
class ExportSnapshot:
    agents: list[dict[str, Any]]
    channels: list[dict[str, Any]]
    mcp: list[dict[str, Any]]
    workflows: list[dict[str, Any]]
    settings: dict[str, Any]
    server: dict[str, Any]
    vault: dict[str, Any]
    schema_version: int | None
    bindings: tuple[ResourceBinding, ...] = ()
    cached_skills: tuple[tuple[str, str, Path], ...] = ()
    managed_skill_updates: tuple[tuple[str, Path], ...] = ()
    skill_warnings: tuple[str, ...] = ()
    agent_instructions: tuple[tuple[str, str], ...] = ()
    channel_ids: tuple[str, ...] = ()
    workflow_ids: tuple[str, ...] = ()
    webhook_routine_bindings: tuple[WebhookRoutineBinding, ...] = ()


_CAMEL_ACRONYM_BOUNDARY = re.compile(r"([A-Z]+)([A-Z][a-z])")
_CAMEL_WORD_BOUNDARY = re.compile(r"([a-z0-9])([A-Z])")
_NON_ALNUM_RUN = re.compile(r"[\W_]+", re.UNICODE)


def _portable_key(raw_id: str, fallback: str) -> str:
    if len(raw_id) <= MAX_AGENT_KEY_LENGTH and AGENT_IMPORT_KEY_PATTERN.match(raw_id):
        return raw_id
    return fallback


def _to_kebab_key(value: str) -> str:
    normalized = unicodedata.normalize("NFC", value)
    spaced = _CAMEL_WORD_BOUNDARY.sub(
        r"\1-\2",
        _CAMEL_ACRONYM_BOUNDARY.sub(r"\1-\2", normalized),
    )
    lowered = unicodedata.normalize("NFC", spaced.lower())
    collapsed = _NON_ALNUM_RUN.sub("-", lowered).strip("-")
    return collapsed[:MAX_AGENT_KEY_LENGTH].rstrip("-")


def _build_agent_keys(
    agents: tuple[dict[str, Any], ...],
    existing_bindings: Sequence[ResourceBinding] = (),
    *,
    error_cls: type[OpenBotSetupError] = ExportError,
) -> dict[str, str]:
    bound_by_id = {
        binding.remote_id: binding.key
        for binding in existing_bindings
        if binding.resource_type == "agent"
    }
    agent_keys: dict[str, str] = {}
    used: set[str] = set()
    for agent in agents:
        agent_id = str(agent["id"])
        bound_key = bound_by_id.get(agent_id)
        if bound_key is None or not is_valid_agent_key(bound_key):
            continue
        folded = bound_key.casefold()
        if folded in used:
            raise error_cls(f"agent: bound key collision for {bound_key!r}")
        agent_keys[agent_id] = bound_key
        used.add(folded)

    for index, agent in enumerate(agents):
        agent_id = str(agent["id"])
        if agent_id in agent_keys:
            continue
        raw_name = agent.get("name")
        base = _to_kebab_key(raw_name) if isinstance(raw_name, str) else ""
        if not base:
            base = _to_kebab_key(agent_id) or f"agent-{index + 1}"
        candidate = base
        suffix_index = 2
        while candidate.casefold() in used:
            suffix = f"-{suffix_index}"
            prefix = base[: MAX_AGENT_KEY_LENGTH - len(suffix)].rstrip("-")
            candidate = f"{prefix}{suffix}" if prefix else suffix.lstrip("-")
            suffix_index += 1
        agent_keys[agent_id] = candidate
        used.add(candidate.casefold())
    return agent_keys


def _is_agent_scoped_key(item: dict[str, Any], agent_id: str) -> bool:
    agents = item.get("agents")
    return isinstance(agents, list) and agent_id in agents


def _remap_vault_entry_agents(
    items: tuple[dict[str, Any], ...],
    agent_keys: dict[str, str],
) -> list[dict[str, Any]]:
    remapped: list[dict[str, Any]] = []
    for item in items:
        copied = copy.deepcopy(item)
        agents = copied.get("agents")
        if isinstance(agents, list):
            copied["agents"] = [
                agent_keys.get(aid, aid)
                for aid in agents
                if isinstance(aid, str)
            ]
        remapped.append(copied)
    return remapped


def _build_vault_snapshot(
    files: OpenBotFilesSnapshot,
    agent_keys: dict[str, str],
) -> dict[str, Any]:
    api_keys: dict[str, str] = {}

    for item in files.vault_api_keys:
        api_keys[item["name"]] = item["key"]

    for plain_keys in files.plain_agent_api_keys.values():
        for name, value in plain_keys.items():
            api_keys.setdefault(name, value)

    return canonical_vault(
        {
            "logins": _remap_vault_entry_agents(files.vault_logins, agent_keys),
            "cards": _remap_vault_entry_agents(files.vault_cards, agent_keys),
            "contact_info": _remap_vault_entry_agents(files.vault_contacts, agent_keys),
            "api_keys": api_keys,
        }
    )


def _agent_api_key_names(
    agent_id: str,
    files: OpenBotFilesSnapshot,
) -> list[str]:
    names = {
        item["name"]
        for item in files.vault_api_keys
        if _is_agent_scoped_key(item, agent_id)
    }
    names.update(files.plain_agent_api_keys.get(agent_id, {}).keys())
    return sorted(names)[:MAX_API_KEY_NAMES]


def _agent_preferences(
    agent: dict[str, Any],
    files: OpenBotFilesSnapshot,
    memory_app_servers: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    agent_id = str(agent["id"])
    prefs: dict[str, Any] = {}
    if agent.get("access"):
        prefs["access"] = agent["access"]
    for opt_key in (
        "computerUse",
        "allowAutomation",
        "allowNewChat",
        "quickAcknowledgement",
        "fastMode",
    ):
        if opt_key in agent and agent[opt_key] is not None:
            if opt_key == "allowNewChat" and not isinstance(agent[opt_key], bool):
                continue
            prefs[opt_key] = agent[opt_key]
    if agent.get("memory") is False:
        prefs["memory"] = False
    else:
        memory_source = extract_agent_memory_source_from_db(
            agent,
            memory_app_servers or {},
        )
        if memory_source is not None:
            prefs["memorySource"] = memory_source
    if agent.get("ultrafast"):
        prefs["ultrafast"] = True
    if agent.get("backupModels") is not None:
        prefs["backupModels"] = copy.deepcopy(agent["backupModels"])
    if agent.get("hiddenAt"):
        prefs["hidden"] = True
    level = files.agent_notification_levels.get(agent_id)
    if level:
        prefs["notificationLevel"] = level
    if agent_id in files.pinned_agent_ids:
        prefs["pinned"] = True
    prefs["autoApprove"] = files.auto_approve_overrides.get(
        agent_id,
        files.default_auto_approve,
    )
    api_key_names = _agent_api_key_names(agent_id, files)
    if api_key_names:
        prefs["apiKeyNames"] = api_key_names
    additional_folders = agent.get("additionalFolders")
    if isinstance(additional_folders, list) and additional_folders:
        prefs["folderCount"] = len(additional_folders)
    return canonical_agent_preferences(prefs)


def _mcp_server_pairs(db: OpenBotDatabaseSnapshot) -> list[tuple[str, dict[str, Any]]]:
    if len(db.mcp_server_ids) == len(db.mcp_servers):
        return list(zip(db.mcp_server_ids, db.mcp_servers, strict=True))
    return [(str(server.get("name", "")), server) for server in db.mcp_servers]


def _build_mcp(
    db: OpenBotDatabaseSnapshot,
    files: OpenBotFilesSnapshot,
) -> list[dict[str, Any]]:
    servers: list[dict[str, Any]] = []
    for server_id, server in _mcp_server_pairs(db):
        allowed = files.mcp_server_agents.get(server_id, None)
        servers.append(
            canonical_mcp_server({**server, "allowAllAgents": allowed is None})
        )
    return servers


def _agent_mcp_servers(
    agent_id: str,
    db: OpenBotDatabaseSnapshot,
    files: OpenBotFilesSnapshot,
) -> list[str]:
    names: list[str] = []
    for server_id, server in _mcp_server_pairs(db):
        allowed = files.mcp_server_agents.get(server_id, None)
        if allowed is None or agent_id not in allowed:
            continue
        name = unicodedata.normalize("NFC", str(server.get("name", "")))
        if name:
            names.append(name)
    return sorted(names)


def _project_owner_routines(
    owner_kind: str,
    owner_ids: Sequence[str],
    routines_by_owner: dict[str, list[dict[str, Any]]],
    webhook_routes: dict[str, str],
    existing_webhook_bindings: Sequence[WebhookRoutineBinding],
    *,
    error_cls: type[OpenBotSetupError] = ExportError,
) -> tuple[
    dict[str, list[dict[str, Any]]],
    dict[str, str],
    list[WebhookRoutineBinding],
]:
    bound_by_routine_id = {
        binding.routine_id: binding.key
        for binding in existing_webhook_bindings
        if binding.owner_kind == owner_kind
    }
    managed_by_owner: dict[str, list[dict[str, Any]]] = {}
    used_all_keys: set[str] = set()
    used_webhook_folded: set[str] = set()
    routine_key_by_id: dict[str, str] = {}

    for owner_id in owner_ids:
        managed = [
            routine
            for routine in routines_by_owner.get(owner_id, [])
            if is_managed_routine(
                routine.get("schedule"),
                routine.get("active", True),
                routine.get("webhook"),
            )
        ]
        managed_by_owner[owner_id] = managed
        for routine in managed:
            if not is_webhook_routine(routine):
                rid = str(routine["key"])
                used_all_keys.add(rid)
                routine_key_by_id[rid] = rid

    for owner_id in owner_ids:
        for routine in managed_by_owner[owner_id]:
            if not is_webhook_routine(routine):
                continue
            rid = str(routine["key"])
            bound_key = bound_by_routine_id.get(rid)
            if not bound_key or unicodedata.normalize("NFC", bound_key) != bound_key:
                continue
            folded = bound_key.casefold()
            if folded in used_webhook_folded or bound_key in used_all_keys:
                raise error_cls(
                    f"{owner_kind} webhook routine: bound key collision for {bound_key!r}"
                )
            routine_key_by_id[rid] = bound_key
            used_all_keys.add(bound_key)
            used_webhook_folded.add(folded)

    projected_by_owner: dict[str, list[dict[str, Any]]] = {}
    webhook_bindings: list[WebhookRoutineBinding] = []
    unbound_index = 0
    for owner_id in owner_ids:
        projected: list[dict[str, Any]] = []
        for routine in managed_by_owner[owner_id]:
            rid = str(routine["key"])
            if is_webhook_routine(routine):
                local_key = routine_key_by_id.get(rid)
                if local_key is None:
                    unbound_index += 1
                    base = unicodedata.normalize("NFC", rid) or f"webhook-{unbound_index}"
                    candidate = base
                    suffix_index = 2
                    while (
                        candidate in used_all_keys
                        or candidate.casefold() in used_webhook_folded
                    ):
                        candidate = f"{base}-{suffix_index}"
                        suffix_index += 1
                    local_key = candidate
                    routine_key_by_id[rid] = local_key
                    used_all_keys.add(local_key)
                    used_webhook_folded.add(local_key.casefold())
                projected.append({**routine, "key": local_key})
                route_id = webhook_routes.get(rid)
                if route_id:
                    webhook_bindings.append(
                        WebhookRoutineBinding(
                            owner_kind=owner_kind,
                            key=local_key,
                            owner_id=owner_id,
                            routine_id=rid,
                            route_id=route_id,
                            last_known_name=unicodedata.normalize(
                                "NFC",
                                str(routine.get("name", "")),
                            ),
                        )
                    )
            else:
                projected.append(routine)
        projected_by_owner[owner_id] = projected

    return projected_by_owner, routine_key_by_id, webhook_bindings


def _build_agents(
    db: OpenBotDatabaseSnapshot,
    files: OpenBotFilesSnapshot,
    existing_bindings: Sequence[ResourceBinding] = (),
    shared_skills: dict[str, Path] | None = None,
    *,
    existing_webhook_bindings: Sequence[WebhookRoutineBinding] = (),
    include_workspace_skills: bool = True,
    error_cls: type[OpenBotSetupError] = ExportError,
    ignore_matcher: SkillIgnoreMatcher | None = None,
) -> tuple[
    list[dict[str, Any]],
    dict[str, str],
    dict[str, str],
    list[WebhookRoutineBinding],
    list[tuple[str, str, Path]],
    tuple[tuple[str, Path], ...],
    tuple[str, ...],
    list[tuple[str, str]],
]:
    managed_agents = tuple(
        agent for agent in db.agents if str(agent["id"]) not in RESERVED_AGENT_IDS
    )
    agent_keys = _build_agent_keys(managed_agents, existing_bindings, error_cls=error_cls)
    shared = shared_skills or {}
    projected_routines_by_agent, routine_key_by_id, agent_webhook_bindings = (
        _project_owner_routines(
            "agent",
            [str(agent["id"]) for agent in managed_agents],
            db.agent_routines,
            db.agent_webhook_routes,
            existing_webhook_bindings,
            error_cls=error_cls,
        )
    )

    exported_agents: list[dict[str, Any]] = []
    cached_skills: list[tuple[str, str, Path]] = []
    managed_occurrences: dict[str, list[tuple[str, Path]]] = {}
    agent_instructions: list[tuple[str, str]] = []
    for agent in managed_agents:
        agent_id = str(agent["id"])
        key = agent_keys[agent_id]
        instr_text = read_workspace_instructions(agent.get("workspacePath"), error_cls=error_cls)
        if instr_text:
            agent_instructions.append((key, instr_text))
        skills: list[str] = []
        if include_workspace_skills:
            managed_dirs, cached_dirs = classify_workspace_skills(
                agent.get("workspacePath"),
                shared,
                error_cls=error_cls,
            )
            managed_refs: list[str] = []
            for slug, source_dir in managed_dirs.items():
                managed_refs.append(slug)
                managed_occurrences.setdefault(slug, []).append((key, source_dir))
            for slug, source_dir in cached_dirs.items():
                cached_skills.append((key, slug, source_dir))
            skills = sorted(managed_refs)
        managed_routines = projected_routines_by_agent.get(agent_id, [])
        mcp_servers = _agent_mcp_servers(agent_id, db, files)
        effective_agent = resolve_agent_runtime_defaults(agent)
        prefs = _agent_preferences(
            effective_agent,
            files,
            db.memory_app_mcp_servers,
        )
        metadata = canonical_agent_metadata(
            {
                **effective_agent,
                "skills": skills,
                "mcpServers": mcp_servers,
                "routines": managed_routines,
                "preferences": prefs,
            }
        )
        exported_agents.append({"key": key, **metadata})

    managed_skill_updates, skill_warnings = (
        resolve_shared_skill_updates(
            managed_occurrences,
            shared,
            error_cls=error_cls,
            ignore_matcher=ignore_matcher,
        )
        if managed_occurrences
        else ((), ())
    )

    return (
        exported_agents,
        agent_keys,
        routine_key_by_id,
        agent_webhook_bindings,
        cached_skills,
        managed_skill_updates,
        skill_warnings,
        sorted(agent_instructions),
    )


def _build_channels(
    db: OpenBotDatabaseSnapshot,
    files: OpenBotFilesSnapshot,
    agent_keys: dict[str, str],
    existing_bindings: Sequence[ResourceBinding] = (),
    *,
    existing_webhook_bindings: Sequence[WebhookRoutineBinding] = (),
    include_empty_channel_ids: frozenset[str] = frozenset(),
    error_cls: type[OpenBotSetupError] = ExportError,
) -> tuple[
    list[dict[str, Any]],
    dict[str, str],
    list[str],
    list[WebhookRoutineBinding],
]:
    bound_by_id = {
        binding.remote_id: binding.key
        for binding in existing_bindings
        if binding.resource_type == "channel"
    }
    used_channel_keys: set[str] = set()
    active_channels: list[tuple[dict[str, Any], str, list[str]]] = []
    for channel in db.channels:
        channel_id = str(channel["id"])
        raw_members = channel.get("members", [])
        members = [
            agent_keys[m["agentId"]]
            for m in raw_members
            if isinstance(m, dict) and m.get("agentId") in agent_keys
        ]
        if not members and channel_id not in include_empty_channel_ids:
            continue
        if len(active_channels) >= MAX_CHANNELS:
            break
        active_channels.append((channel, channel_id, members))
        bound_key = bound_by_id.get(channel_id)
        if bound_key is not None:
            folded = bound_key.casefold()
            if folded in used_channel_keys:
                raise error_cls(f"channel: bound key collision for {bound_key!r}")
            used_channel_keys.add(folded)

    projected_routines_by_channel, _, channel_webhook_bindings = _project_owner_routines(
        "channel",
        [channel_id for _, channel_id, _ in active_channels],
        db.channel_routines,
        db.channel_webhook_routes,
        existing_webhook_bindings,
        error_cls=error_cls,
    )

    channel_entries: list[tuple[str, dict[str, Any]]] = []
    channel_keys: dict[str, str] = {}
    for index, (channel, channel_id, members) in enumerate(active_channels):
        key = bound_by_id.get(channel_id)
        if key is None:
            base = _portable_key(channel_id, f"channel-{index + 1}")
            key = base
            suffix_index = 2
            while key.casefold() in used_channel_keys:
                key = f"{base}-{suffix_index}"
                suffix_index += 1
            used_channel_keys.add(key.casefold())
        channel_keys[channel_id] = key
        lead_id = channel.get("leadAgentId")
        lead = agent_keys.get(lead_id) if isinstance(lead_id, str) else None
        channel_input: dict[str, Any] = {
            "key": key,
            "name": channel.get("name", ""),
            "title": channel.get("title", ""),
            "instructions": channel.get("instructions", ""),
            "members": members,
            "lead": lead,
            "archived": bool(channel.get("archived", False)),
            "routines": projected_routines_by_channel.get(channel_id, []),
        }
        if "isolated" in channel and channel["isolated"] is not None:
            channel_input["isolated"] = channel["isolated"]
        if channel.get("icon"):
            channel_input["icon"] = channel["icon"]
        retry_rule = normalize_channel_retry_rule(channel.get("retryRule"))
        if retry_rule is not None:
            channel_input["retryRule"] = retry_rule
        parallel_limit = normalize_channel_parallel_limit(channel.get("parallelLimit"))
        if parallel_limit is not None:
            channel_input["parallelLimit"] = parallel_limit
        assignment_limit = normalize_channel_assignment_limit(channel.get("assignmentLimit"))
        if assignment_limit is not None:
            channel_input["assignmentLimit"] = assignment_limit
        if channel_id in files.pinned_channel_ids:
            channel_input["pinned"] = True
        channel_entries.append((channel_id, canonical_channel(channel_input)))
    channel_entries.sort(key=lambda pair: str(pair[1]["key"]))
    channels = [pair[1] for pair in channel_entries]
    ordered_channel_ids = [pair[0] for pair in channel_entries]
    return channels, channel_keys, ordered_channel_ids, channel_webhook_bindings


def _remap_workflow_graph(
    graph: dict[str, Any],
    agent_keys: dict[str, str],
    channel_keys: dict[str, str],
) -> dict[str, Any]:
    nodes: list[dict[str, Any]] = []
    for node in graph.get("nodes", []):
        copied = copy.deepcopy(node)
        fields = copied.get("fields")
        if isinstance(fields, dict):
            if isinstance(fields.get("agentId"), str) and fields["agentId"] in agent_keys:
                fields["agentId"] = agent_keys[fields["agentId"]]
            if isinstance(fields.get("channelId"), str) and fields["channelId"] in channel_keys:
                fields["channelId"] = channel_keys[fields["channelId"]]
        nodes.append(copied)
    return {
        "nodes": nodes,
        "edges": copy.deepcopy(graph.get("edges", [])),
        "strokes": copy.deepcopy(graph.get("strokes", [])),
    }


def _remap_position_node_key(
    node_key: str,
    agent_keys: dict[str, str],
    routine_key_by_id: dict[str, str],
) -> str | None:
    if node_key.startswith("agent:"):
        agent_id = node_key[len("agent:") :]
        mapped = agent_keys.get(agent_id)
        return f"agent:{mapped}" if mapped else None
    if node_key.startswith("routine:"):
        routine_id = node_key[len("routine:") :]
        mapped_routine = routine_key_by_id.get(routine_id)
        return f"routine:{mapped_routine}" if mapped_routine else None
    return node_key


def _build_workflows(
    db: OpenBotDatabaseSnapshot,
    agent_keys: dict[str, str],
    channel_keys: dict[str, str],
) -> tuple[list[dict[str, Any]], list[str]]:
    wf_limit = db.workflows[:MAX_WORKFLOWS]
    raw_ids = (
        list(db.workflow_ids[: len(wf_limit)])
        if len(db.workflow_ids) == len(db.workflows)
        else [str(wf.get("title", "")) for wf in wf_limit]
    )
    paired = [
        (
            wf_id,
            canonical_workflow(
                {
                    "title": workflow["title"],
                    "graph": _remap_workflow_graph(workflow["graph"], agent_keys, channel_keys),
                    "format": workflow["format"],
                }
            ),
        )
        for wf_id, workflow in zip(raw_ids, wf_limit, strict=True)
    ]
    paired.sort(
        key=lambda pair: (
            unicodedata.normalize("NFC", str(pair[1].get("title", ""))),
            pair[0],
        )
    )
    return [pair[1] for pair in paired], [pair[0] for pair in paired]


def _build_settings(
    db: OpenBotDatabaseSnapshot,
    files: OpenBotFilesSnapshot,
    agent_keys: dict[str, str],
    channel_keys: dict[str, str],
    routine_key_by_id: dict[str, str],
) -> dict[str, Any]:
    section_name_by_id: dict[str, str] = {}
    for section in files.sidebar_sections:
        sec_id = section.get("id")
        sec_name = section.get("name")
        if (
            isinstance(sec_id, str)
            and sec_id
            and sec_id not in section_name_by_id
            and isinstance(sec_name, str)
        ):
            section_name_by_id[sec_id] = unicodedata.normalize("NFC", sec_name)

    parent_by_section_id = resolve_sidebar_folder_parents(
        files.sidebar_sections,
        files.sidebar_section_order,
    )
    agents_by_section: dict[str, list[str]] = {}
    channels_by_section: dict[str, list[str]] = {}
    for chat_id, sec_id in files.sidebar_agent_assignments.items():
        if chat_id in agent_keys:
            agents_by_section.setdefault(sec_id, []).append(agent_keys[chat_id])
        elif chat_id in channel_keys:
            channels_by_section.setdefault(sec_id, []).append(channel_keys[chat_id])

    sidebar_sections: list[dict[str, Any]] = []
    for sec_id, sec_name in section_name_by_id.items():
        entry: dict[str, Any] = {"name": sec_name}
        parent_id = parent_by_section_id.get(sec_id)
        if parent_id is not None and parent_id in section_name_by_id:
            entry["parent"] = section_name_by_id[parent_id]
        entry["agentKeys"] = list(agents_by_section.get(sec_id, ()))
        entry["channelKeys"] = list(channels_by_section.get(sec_id, ()))
        sidebar_sections.append(entry)

    routine_flows = [
        {
            "routineKey": routine_key_by_id[link["routineId"]],
            "fromAgentKey": agent_keys[link["fromAgentId"]],
            "toAgentKey": agent_keys[link["toAgentId"]],
            "instruction": link["instruction"],
        }
        for link in db.routine_flow_links
        if link["fromAgentId"] in agent_keys
        and link["toAgentId"] in agent_keys
        and link["routineId"] in routine_key_by_id
    ]

    positions: list[dict[str, Any]] = []
    for agent_id, pos_list in db.routine_flow_positions.items():
        agent_key = agent_keys.get(agent_id)
        if not agent_key:
            continue
        for pos in pos_list:
            mapped_key = _remap_position_node_key(
                pos["nodeKey"],
                agent_keys,
                routine_key_by_id,
            )
            if mapped_key:
                positions.append(
                    {
                        "agentKey": agent_key,
                        "nodeKey": mapped_key,
                        "x": pos["x"],
                        "y": pos["y"],
                    }
                )

    return canonical_settings(
        {
            "customProviders": [copy.deepcopy(p) for p in files.custom_providers],
            "customAgents": [copy.deepcopy(a) for a in files.custom_agents],
            "sidebarSections": sidebar_sections,
            "routineFlows": routine_flows,
            "cleared": [],
            "routineFlowPositions": positions,
        }
    )


def _snapshot_bindings(
    db: OpenBotDatabaseSnapshot,
    agents: list[dict[str, Any]],
    agent_keys: dict[str, str],
    channels: list[dict[str, Any]],
    channel_keys: dict[str, str],
    mcp: list[dict[str, Any]],
    workflows: list[dict[str, Any]],
    ordered_workflow_ids: Sequence[str] = (),
) -> tuple[ResourceBinding, ...]:
    bindings: list[ResourceBinding] = []
    agents_by_key = {entry["key"]: entry for entry in agents}
    for agent_id, key in agent_keys.items():
        agent = agents_by_key[key]
        bindings.append(
            ResourceBinding(
                resource_type="agent",
                key=key,
                remote_id=agent_id,
                last_known_name=unicodedata.normalize("NFC", str(agent.get("name", ""))),
            )
        )
    channels_by_key = {entry["key"]: entry for entry in channels}
    for channel_id, key in channel_keys.items():
        channel = channels_by_key[key]
        bindings.append(
            ResourceBinding(
                resource_type="channel",
                key=key,
                remote_id=channel_id,
                last_known_name=unicodedata.normalize("NFC", str(channel.get("name", ""))),
            )
        )
    if len(db.mcp_server_ids) == len(mcp):
        mcp_seen_keys: set[str] = set()
        for server_id, server in zip(db.mcp_server_ids, mcp, strict=True):
            name = unicodedata.normalize("NFC", str(server.get("name", "")))
            if not name or name.casefold() in mcp_seen_keys:
                continue
            mcp_seen_keys.add(name.casefold())
            bindings.append(
                ResourceBinding(
                    resource_type="mcp",
                    key=name,
                    remote_id=server_id,
                    last_known_name=name,
                )
            )
    if len(db.workflow_ids) == len(db.workflows) and len(ordered_workflow_ids) == len(workflows):
        title_counts: dict[str, int] = {}
        for wf in workflows:
            title = unicodedata.normalize("NFC", str(wf.get("title", "")))
            if title:
                folded = title.casefold()
                title_counts[folded] = title_counts.get(folded, 0) + 1
        for workflow_id, wf in zip(ordered_workflow_ids, workflows, strict=True):
            title = unicodedata.normalize("NFC", str(wf.get("title", "")))
            if title and title_counts.get(title.casefold()) == 1:
                bindings.append(
                    ResourceBinding(
                        resource_type="workflow",
                        key=title,
                        remote_id=workflow_id,
                        last_known_name=title,
                    )
                )
    return tuple(sorted(bindings, key=lambda b: (b.resource_type, b.key)))


def build_export_snapshot(
    db: OpenBotDatabaseSnapshot,
    files: OpenBotFilesSnapshot,
    existing_bindings: Sequence[ResourceBinding] = (),
    shared_skills: dict[str, Path] | None = None,
    *,
    existing_webhook_bindings: Sequence[WebhookRoutineBinding] = (),
    include_empty_channel_ids: frozenset[str] = frozenset(),
    include_workspace_skills: bool = True,
    error_cls: type[OpenBotSetupError] = ExportError,
    ignore_matcher: SkillIgnoreMatcher | None = None,
) -> ExportSnapshot:
    (
        agents,
        agent_keys,
        routine_key_by_id,
        agent_webhook_bindings,
        cached_skills,
        managed_skill_updates,
        skill_warnings,
        agent_instructions,
    ) = _build_agents(
        db,
        files,
        existing_bindings,
        shared_skills,
        existing_webhook_bindings=existing_webhook_bindings,
        include_workspace_skills=include_workspace_skills,
        error_cls=error_cls,
        ignore_matcher=ignore_matcher,
    )
    channels, channel_keys, ordered_channel_ids, channel_webhook_bindings = _build_channels(
        db,
        files,
        agent_keys,
        existing_bindings,
        existing_webhook_bindings=existing_webhook_bindings,
        include_empty_channel_ids=include_empty_channel_ids,
        error_cls=error_cls,
    )
    mcp = _build_mcp(db, files)
    workflows, ordered_workflow_ids = _build_workflows(db, agent_keys, channel_keys)
    settings = _build_settings(db, files, agent_keys, channel_keys, routine_key_by_id)
    server = copy.deepcopy(files.server_preferences)
    vault = _build_vault_snapshot(files, agent_keys)
    bindings = _snapshot_bindings(
        db,
        agents,
        agent_keys,
        channels,
        channel_keys,
        mcp,
        workflows[:MAX_WORKFLOWS],
        ordered_workflow_ids[:MAX_WORKFLOWS],
    )
    webhook_routine_bindings = tuple(
        sorted(
            (*agent_webhook_bindings, *channel_webhook_bindings),
            key=lambda item: (item.owner_kind, item.key),
        )
    )
    return ExportSnapshot(
        agents=agents,
        channels=channels,
        mcp=mcp,
        workflows=workflows,
        settings=settings,
        server=server,
        vault=vault,
        schema_version=db.schema_version,
        bindings=bindings,
        cached_skills=tuple(cached_skills),
        managed_skill_updates=managed_skill_updates,
        skill_warnings=skill_warnings,
        agent_instructions=tuple(agent_instructions),
        channel_ids=tuple(ordered_channel_ids),
        workflow_ids=tuple(ordered_workflow_ids),
        webhook_routine_bindings=webhook_routine_bindings,
    )
