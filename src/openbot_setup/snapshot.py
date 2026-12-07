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
)
from .domain import ResourceBinding, is_valid_agent_key
from .errors import ExportError, OpenBotSetupError
from .openbot_db import OpenBotDatabaseSnapshot
from .openbot_files import OpenBotFilesSnapshot, resolve_sidebar_folder_parents
from .instructions import read_workspace_instructions
from .skills import classify_workspace_skills, skill_tree_manifest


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
    skill_warnings: tuple[str, ...] = ()
    agent_instructions: tuple[tuple[str, str], ...] = ()
    channel_ids: tuple[str, ...] = ()
    workflow_ids: tuple[str, ...] = ()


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

    return {
        "logins": _remap_vault_entry_agents(files.vault_logins, agent_keys),
        "cards": _remap_vault_entry_agents(files.vault_cards, agent_keys),
        "contact_info": _remap_vault_entry_agents(files.vault_contacts, agent_keys),
        "api_keys": {k: api_keys[k] for k in sorted(api_keys)},
    }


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
) -> dict[str, Any]:
    agent_id = str(agent["id"])
    prefs: dict[str, Any] = {}
    if agent.get("access"):
        prefs["access"] = agent["access"]
    if "computerUse" in agent and agent["computerUse"] is not None:
        prefs["computerUse"] = agent["computerUse"]
    if "allowAutomation" in agent and agent["allowAutomation"] is not None:
        prefs["allowAutomation"] = agent["allowAutomation"]
    if "allowNewChat" in agent and agent["allowNewChat"] is not None:
        prefs["allowNewChat"] = agent["allowNewChat"]
    if "quickAcknowledgement" in agent and agent["quickAcknowledgement"] is not None:
        prefs["quickAcknowledgement"] = agent["quickAcknowledgement"]
    if agent.get("memory") is False:
        prefs["memory"] = False
    if "fastMode" in agent and agent["fastMode"] is not None:
        prefs["fastMode"] = agent["fastMode"]
    if agent.get("ultrafast"):
        prefs["ultrafast"] = True
    if agent.get("backupModels") is not None:
        prefs["backupModels"] = copy.deepcopy(agent["backupModels"])
    if agent.get("hiddenAt"):
        prefs["hidden"] = True
        prefs["hiddenWorks"] = True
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
    return prefs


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
        copied = copy.deepcopy(server)
        allowed = files.mcp_server_agents.get(server_id, None)
        copied["allowAllAgents"] = allowed is None
        servers.append(copied)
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


def _build_agents(
    db: OpenBotDatabaseSnapshot,
    files: OpenBotFilesSnapshot,
    existing_bindings: Sequence[ResourceBinding] = (),
    shared_skills: dict[str, Path] | None = None,
    *,
    include_workspace_skills: bool = True,
    error_cls: type[OpenBotSetupError] = ExportError,
) -> tuple[
    list[dict[str, Any]],
    dict[str, str],
    set[str],
    list[tuple[str, str, Path]],
    list[str],
    list[tuple[str, str]],
]:
    agent_keys = _build_agent_keys(db.agents, existing_bindings, error_cls=error_cls)
    shared = shared_skills or {}

    routine_keys: set[str] = set()
    exported_agents: list[dict[str, Any]] = []
    cached_skills: list[tuple[str, str, Path]] = []
    skill_warnings: list[str] = []
    agent_instructions: list[tuple[str, str]] = []
    for agent in db.agents:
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
                if skill_tree_manifest(source_dir) != skill_tree_manifest(shared[slug]):
                    skill_warnings.append(
                        f"managed skill {slug!r} in agent {key!r} differs from library copy; library copy preserved"
                    )
            for slug, source_dir in cached_dirs.items():
                cached_skills.append((key, slug, source_dir))
            skills = sorted(managed_refs)
        all_routines = db.agent_routines.get(agent_id, [])
        for routine in all_routines:
            routine_keys.add(str(routine["key"]))
        recurring_routines = sorted(
            (
                copy.deepcopy(r)
                for r in all_routines
                if r.get("schedule", {}).get("kind") != "once"
            ),
            key=lambda r: str(r["key"]),
        )
        one_time_routines = sorted(
            (
                copy.deepcopy(r)
                for r in all_routines
                if r.get("schedule", {}).get("kind") == "once"
            ),
            key=lambda r: str(r["key"]),
        )

        entry: dict[str, Any] = {
            "key": key,
            "name": agent.get("name", ""),
            "title": agent.get("title", ""),
            "description": agent.get("description", ""),
            "avatarSeed": agent.get("avatarSeed", ""),
            "avatarHue": agent.get("avatarHue"),
        }
        if agent.get("avatarColor"):
            entry["avatarColor"] = agent["avatarColor"]
        if agent.get("chatColor"):
            entry["chatColor"] = agent["chatColor"]
        if agent.get("liveVoice"):
            entry["liveVoice"] = agent["liveVoice"]
        if agent.get("spokenVoice"):
            entry["spokenVoice"] = agent["spokenVoice"]
        entry["avatar"] = None
        entry["provider"] = agent.get("provider")
        entry["model"] = agent.get("model")
        entry["reasoningEffort"] = agent.get("reasoningEffort")
        entry["notifications"] = bool(agent.get("notifications", True))
        if agent.get("busyMessageMode"):
            entry["busyMessageMode"] = agent["busyMessageMode"]
        if "taskLimit" in agent and agent["taskLimit"] is not None:
            entry["taskLimit"] = agent["taskLimit"]
        entry["skills"] = skills
        entry["mcpServers"] = _agent_mcp_servers(agent_id, db, files)
        entry["files"] = None
        entry["routines"] = recurring_routines
        if one_time_routines:
            entry["oneTimeRoutines"] = one_time_routines
        entry["preferences"] = _agent_preferences(agent, files)
        exported_agents.append(entry)

    return (
        exported_agents,
        agent_keys,
        routine_keys,
        cached_skills,
        skill_warnings,
        sorted(agent_instructions),
    )


def _build_channels(
    db: OpenBotDatabaseSnapshot,
    files: OpenBotFilesSnapshot,
    agent_keys: dict[str, str],
    existing_bindings: Sequence[ResourceBinding] = (),
    *,
    include_empty_channel_ids: frozenset[str] = frozenset(),
    error_cls: type[OpenBotSetupError] = ExportError,
) -> tuple[list[dict[str, Any]], dict[str, str], list[str]]:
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
        all_routines = db.channel_routines.get(channel_id, [])
        recurring = sorted(
            (
                copy.deepcopy(r)
                for r in all_routines
                if r.get("schedule", {}).get("kind") != "once"
            ),
            key=lambda r: str(r["key"]),
        )
        one_time = sorted(
            (
                copy.deepcopy(r)
                for r in all_routines
                if r.get("schedule", {}).get("kind") == "once"
            ),
            key=lambda r: str(r["key"]),
        )
        entry: dict[str, Any] = {
            "key": key,
            "name": channel.get("name", ""),
            "title": channel.get("title", ""),
            "instructions": channel.get("instructions", ""),
            "members": members,
            "lead": lead,
        }
        if "isolated" in channel and channel["isolated"] is not None:
            entry["isolated"] = channel["isolated"]
        if channel.get("icon"):
            entry["icon"] = channel["icon"]
        entry["image"] = None
        entry["archived"] = bool(channel.get("archived", False))
        if channel_id in files.pinned_channel_ids:
            entry["pinned"] = True
        entry["routines"] = recurring
        if one_time:
            entry["oneTimeRoutines"] = one_time
        channel_entries.append((channel_id, entry))
    channel_entries.sort(key=lambda pair: str(pair[1]["key"]))
    channels = [pair[1] for pair in channel_entries]
    ordered_channel_ids = [pair[0] for pair in channel_entries]
    return channels, channel_keys, ordered_channel_ids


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
    routine_keys: set[str],
) -> str | None:
    if node_key.startswith("agent:"):
        agent_id = node_key[len("agent:") :]
        mapped = agent_keys.get(agent_id)
        return f"agent:{mapped}" if mapped else None
    if node_key.startswith("routine:"):
        routine_id = node_key[len("routine:") :]
        return node_key if routine_id in routine_keys else None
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
            {
                "title": workflow["title"],
                "graph": _remap_workflow_graph(workflow["graph"], agent_keys, channel_keys),
                "format": workflow["format"],
            },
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
    routine_keys: set[str],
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
        entry["agentKeys"] = sorted(set(agents_by_section.get(sec_id, ())))
        entry["channelKeys"] = sorted(set(channels_by_section.get(sec_id, ())))
        sidebar_sections.append(entry)
    sidebar_sections.sort(key=lambda item: str(item["name"]))

    routine_flows = sorted(
        (
            {
                "routineKey": link["routineId"],
                "fromAgentKey": agent_keys[link["fromAgentId"]],
                "toAgentKey": agent_keys[link["toAgentId"]],
                "instruction": link["instruction"],
            }
            for link in db.routine_flow_links
            if link["fromAgentId"] in agent_keys
            and link["toAgentId"] in agent_keys
            and link["routineId"] in routine_keys
        ),
        key=lambda flow: (flow["routineKey"], flow["fromAgentKey"], flow["toAgentKey"]),
    )

    positions: list[dict[str, Any]] = []
    for agent_id, pos_list in db.routine_flow_positions.items():
        agent_key = agent_keys.get(agent_id)
        if not agent_key:
            continue
        for pos in pos_list:
            mapped_key = _remap_position_node_key(
                pos["nodeKey"],
                agent_keys,
                routine_keys,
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
    positions.sort(key=lambda pos: (pos["agentKey"], pos["nodeKey"]))

    settings: dict[str, Any] = {
        "customProviders": [copy.deepcopy(p) for p in files.custom_providers],
        "customAgents": [copy.deepcopy(a) for a in files.custom_agents],
        "sidebarSections": sidebar_sections,
        "routineFlows": routine_flows,
        "cleared": [],
    }
    if positions:
        settings["routineFlowPositions"] = positions
    return settings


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
    include_empty_channel_ids: frozenset[str] = frozenset(),
    include_workspace_skills: bool = True,
    error_cls: type[OpenBotSetupError] = ExportError,
) -> ExportSnapshot:
    agents, agent_keys, routine_keys, cached_skills, skill_warnings, agent_instructions = _build_agents(
        db,
        files,
        existing_bindings,
        shared_skills,
        include_workspace_skills=include_workspace_skills,
        error_cls=error_cls,
    )
    channels, channel_keys, ordered_channel_ids = _build_channels(
        db,
        files,
        agent_keys,
        existing_bindings,
        include_empty_channel_ids=include_empty_channel_ids,
        error_cls=error_cls,
    )
    mcp = _build_mcp(db, files)
    workflows, ordered_workflow_ids = _build_workflows(db, agent_keys, channel_keys)
    settings = _build_settings(db, files, agent_keys, channel_keys, routine_keys)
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
        skill_warnings=tuple(skill_warnings),
        agent_instructions=tuple(agent_instructions),
        channel_ids=tuple(ordered_channel_ids),
        workflow_ids=tuple(ordered_workflow_ids),
    )
