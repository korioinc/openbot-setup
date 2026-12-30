from __future__ import annotations

import copy
import os
import stat
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .constants import (
    AGENTS_DIRNAME,
    AGENT_METADATA_FILENAME,
)
from .context import current_repository_root
from .domain import (
    canonical_webhook_config,
    desired_agent_memory_source,
    is_managed_routine,
    is_webhook_routine,
    normalize_channel_assignment_limit,
    normalize_channel_parallel_limit,
    normalize_channel_retry_rule,
)
from .errors import FormatError
from .filesystem import is_regular_file, render_json_bytes, write_bytes_atomic
from .local_state import (
    _normalize_sidebar_section,
    load_desired_state,
    normalize_custom_agent,
    normalize_custom_provider,
    normalize_vault_for_plan,
    normalize_workflow_for_plan,
)


@dataclass(frozen=True)
class FormatResult:
    config_dir: Path
    changed_files: tuple[str, ...]
    checked_count: int
    check_only: bool

    @property
    def changed(self) -> bool:
        return bool(self.changed_files)


def canonical_routine(routine: dict[str, Any], *, is_agent: bool) -> dict[str, Any]:
    raw_name = routine.get("name", "")
    raw_instruction = routine.get("instruction", "")
    raw_timezone = routine.get("timezone", "UTC")
    entry: dict[str, Any] = {
        "key": str(routine["key"]),
        "name": "" if raw_name is None else str(raw_name),
        "instruction": "" if raw_instruction is None else str(raw_instruction),
        "active": bool(routine.get("active", True)),
        "timezone": "UTC" if raw_timezone is None else str(raw_timezone),
    }
    if is_webhook_routine(routine):
        entry["webhook"] = canonical_webhook_config(routine["webhook"])
    else:
        entry["schedule"] = copy.deepcopy(routine.get("schedule", {}))
    entry["limitPolicy"] = (
        str(routine["limitPolicy"])
        if routine.get("limitPolicy") is not None
        else "wait"
    )
    entry["missedPolicy"] = (
        str(routine["missedPolicy"])
        if routine.get("missedPolicy") is not None
        else "skip"
    )
    if is_agent:
        entry["runIn"] = (
            str(routine["runIn"])
            if routine.get("runIn") is not None
            else "chat"
        )
    return entry


def canonical_routines(
    routines: Sequence[dict[str, Any]],
    *,
    is_agent: bool,
) -> list[dict[str, Any]]:
    return sorted(
        (
            canonical_routine(r, is_agent=is_agent)
            for r in routines
            if isinstance(r, dict)
            and is_managed_routine(r.get("schedule"), r.get("active", True), r.get("webhook"))
        ),
        key=lambda r: str(r["key"]),
    )


def canonical_agent_preferences(prefs: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if prefs.get("access"):
        out["access"] = prefs["access"]
    for opt_key in (
        "computerUse",
        "allowAutomation",
        "allowNewChat",
        "quickAcknowledgement",
    ):
        if opt_key in prefs and prefs[opt_key] is not None:
            out[opt_key] = copy.deepcopy(prefs[opt_key])
    if prefs.get("memory") is False:
        out["memory"] = False
    else:
        memory_source = desired_agent_memory_source(prefs)
        if memory_source is not None:
            out["memorySource"] = memory_source
    if "fastMode" in prefs and prefs["fastMode"] is not None:
        out["fastMode"] = copy.deepcopy(prefs["fastMode"])
    if prefs.get("ultrafast"):
        out["ultrafast"] = True
    if prefs.get("backupModels") is not None:
        out["backupModels"] = copy.deepcopy(prefs["backupModels"])
    if prefs.get("hidden"):
        out["hidden"] = True
        out["hiddenWorks"] = True
    level = prefs.get("notificationLevel")
    if level:
        out["notificationLevel"] = level
    if prefs.get("pinned"):
        out["pinned"] = True
    out["autoApprove"] = bool(prefs.get("autoApprove", True))
    raw_api_keys = prefs.get("apiKeyNames")
    if isinstance(raw_api_keys, list):
        api_key_names = sorted({str(name) for name in raw_api_keys if isinstance(name, str)})
        if api_key_names:
            out["apiKeyNames"] = api_key_names
    folder_count = prefs.get("folderCount")
    if isinstance(folder_count, int) and not isinstance(folder_count, bool) and folder_count > 0:
        out["folderCount"] = folder_count
    return out


def canonical_agent_metadata(agent: dict[str, Any]) -> dict[str, Any]:
    raw_name = agent.get("name", "")
    raw_title = agent.get("title", "")
    raw_desc = agent.get("description", "")
    raw_seed = agent.get("avatarSeed", "")
    entry: dict[str, Any] = {
        "name": "" if raw_name is None else str(raw_name),
        "title": "" if raw_title is None else str(raw_title),
        "description": "" if raw_desc is None else str(raw_desc),
        "avatarSeed": "" if raw_seed is None else str(raw_seed),
        "avatarHue": agent.get("avatarHue"),
    }
    for opt_key in ("avatarColor", "chatColor", "liveVoice", "spokenVoice"):
        if agent.get(opt_key):
            entry[opt_key] = agent[opt_key]
    entry["avatar"] = None
    entry["provider"] = agent.get("provider")
    entry["model"] = agent.get("model")
    entry["reasoningEffort"] = agent.get("reasoningEffort")
    entry["notifications"] = bool(agent.get("notifications", True))
    if agent.get("busyMessageMode"):
        entry["busyMessageMode"] = agent["busyMessageMode"]
    if "taskLimit" in agent and agent["taskLimit"] is not None:
        entry["taskLimit"] = agent["taskLimit"]
    entry["skills"] = sorted(str(s) for s in agent.get("skills", []) if isinstance(s, str))
    entry["mcpServers"] = sorted(
        {
            unicodedata.normalize("NFC", str(m))
            for m in agent.get("mcpServers", [])
            if isinstance(m, str) and m
        }
    )
    entry["files"] = None
    entry["routines"] = canonical_routines(agent.get("routines", []), is_agent=True)
    raw_prefs = agent.get("preferences")
    entry["preferences"] = canonical_agent_preferences(
        raw_prefs if isinstance(raw_prefs, dict) else {}
    )
    return entry


def canonical_channel(channel: dict[str, Any]) -> dict[str, Any]:
    raw_name = channel.get("name", "")
    raw_title = channel.get("title", "")
    raw_instructions = channel.get("instructions", "")
    entry: dict[str, Any] = {
        "key": str(channel["key"]),
        "name": "" if raw_name is None else str(raw_name),
        "title": "" if raw_title is None else str(raw_title),
        "instructions": "" if raw_instructions is None else str(raw_instructions),
        "members": [str(m) for m in channel.get("members", [])],
        "lead": channel.get("lead"),
    }
    if "isolated" in channel and channel["isolated"] is not None:
        entry["isolated"] = channel["isolated"]
    if channel.get("icon"):
        entry["icon"] = channel["icon"]
    retry_rule = normalize_channel_retry_rule(channel.get("retryRule"))
    if retry_rule is not None:
        entry["retryRule"] = retry_rule
    parallel_limit = normalize_channel_parallel_limit(channel.get("parallelLimit"))
    if parallel_limit is not None:
        entry["parallelLimit"] = parallel_limit
    assignment_limit = normalize_channel_assignment_limit(channel.get("assignmentLimit"))
    if assignment_limit is not None:
        entry["assignmentLimit"] = assignment_limit
    entry["image"] = None
    entry["archived"] = bool(channel.get("archived", False))
    if channel.get("pinned"):
        entry["pinned"] = True
    entry["routines"] = canonical_routines(channel.get("routines", []), is_agent=False)
    return entry


def canonical_mcp_server(server: dict[str, Any]) -> dict[str, Any]:
    raw_name = server.get("name", "")
    raw_transport = server.get("transport", "stdio")
    raw_command = server.get("command", "")
    raw_workdir = server.get("workingDirectory", "")
    raw_url = server.get("url", "")
    return {
        "id": "",
        "name": "" if raw_name is None else str(raw_name),
        "transport": "stdio" if raw_transport is None else str(raw_transport),
        "enabled": bool(server.get("enabled", True)),
        "command": "" if raw_command is None else str(raw_command),
        "args": [str(item) for item in server.get("args", [])],
        "env": copy.deepcopy(list(server.get("env", []))),
        "envPassthrough": [str(item) for item in server.get("envPassthrough", [])],
        "workingDirectory": "" if raw_workdir is None else str(raw_workdir),
        "url": "" if raw_url is None else str(raw_url),
        "headers": copy.deepcopy(list(server.get("headers", []))),
        "allowAllAgents": bool(server.get("allowAllAgents", False)),
    }


def canonical_workflow(workflow: dict[str, Any]) -> dict[str, Any]:
    norm = normalize_workflow_for_plan(workflow)
    return {
        "title": norm["title"],
        "graph": norm["graph"],
        "format": norm["format"],
    }


def canonical_settings(settings: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "customProviders": [
            normalize_custom_provider(p)
            for p in settings.get("customProviders", [])
            if isinstance(p, dict)
        ],
        "customAgents": [
            normalize_custom_agent(a)
            for a in settings.get("customAgents", [])
            if isinstance(a, dict)
        ],
        "sidebarSections": sorted(
            (
                _normalize_sidebar_section(s)
                for s in settings.get("sidebarSections", [])
                if isinstance(s, dict)
            ),
            key=lambda s: str(s["name"]),
        ),
        "routineFlows": sorted(
            (
                {
                    "routineKey": str(f["routineKey"]),
                    "fromAgentKey": str(f["fromAgentKey"]),
                    "toAgentKey": str(f["toAgentKey"]),
                    "instruction": str(f.get("instruction", "")),
                }
                for f in settings.get("routineFlows", [])
                if isinstance(f, dict)
            ),
            key=lambda f: (f["routineKey"], f["fromAgentKey"], f["toAgentKey"]),
        ),
        "cleared": copy.deepcopy(list(settings.get("cleared", []))),
    }
    positions = sorted(
        (
            {
                "agentKey": str(p["agentKey"]),
                "nodeKey": str(p["nodeKey"]),
                "x": float(p["x"]),
                "y": float(p["y"]),
            }
            for p in settings.get("routineFlowPositions", [])
            if isinstance(p, dict)
        ),
        key=lambda p: (p["agentKey"], p["nodeKey"]),
    )
    if positions:
        out["routineFlowPositions"] = positions
    return out


def canonical_vault(vault: dict[str, Any]) -> dict[str, Any]:
    return normalize_vault_for_plan(vault)


def format_openbot(
    *,
    config_dir: Path | None = None,
    check: bool = False,
) -> FormatResult:
    resolved_config = (config_dir or current_repository_root()).resolve()
    desired = load_desired_state(resolved_config)

    expected_payloads: dict[str, bytes] = {
        "channels.json": render_json_bytes(
            sorted(
                (canonical_channel(c) for c in desired.channels),
                key=lambda c: str(c["key"]),
            )
        ),
        "mcp.json": render_json_bytes(
            [canonical_mcp_server(m) for m in desired.mcp]
        ),
        "server.json": render_json_bytes(desired.server),
        "settings.json": render_json_bytes(canonical_settings(desired.settings)),
        "vault.json": render_json_bytes(canonical_vault(desired.vault)),
        "workflows.json": render_json_bytes(
            sorted(
                (canonical_workflow(w) for w in desired.workflows),
                key=lambda w: unicodedata.normalize("NFC", str(w["title"])),
            )
        ),
    }
    for agent in sorted(desired.agents, key=lambda a: str(a["key"])):
        rel = f"{AGENTS_DIRNAME}/{agent['key']}/{AGENT_METADATA_FILENAME}"
        expected_payloads[rel] = render_json_bytes(canonical_agent_metadata(agent))

    pending: list[tuple[str, Path, bytes]] = []
    for rel_path in sorted(expected_payloads):
        target = resolved_config / rel_path
        if not is_regular_file(target):
            raise FormatError(f"managed configuration target is not a regular file: {target}")
        expected_bytes = expected_payloads[rel_path]
        if target.read_bytes() != expected_bytes:
            pending.append((rel_path, target, expected_bytes))

    if not check:
        for _, target, expected_bytes in pending:
            if not is_regular_file(target):
                raise FormatError(f"managed configuration target is not a regular file: {target}")
            mode = stat.S_IMODE(target.lstat().st_mode) if os.name == "posix" else None
            write_bytes_atomic(target, expected_bytes, mode=mode)

    return FormatResult(
        config_dir=resolved_config,
        changed_files=tuple(rel for rel, _, _ in pending),
        checked_count=len(expected_payloads),
        check_only=check,
    )
