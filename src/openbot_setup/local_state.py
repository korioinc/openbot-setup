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
    AGENT_METADATA_FILENAME,
    API_KEY_NAME_PATTERN,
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
    RESERVED_MCP_SERVER_NAMES,
    SIDEBAR_MAX_FOLDER_DEPTH,
    SIDEBAR_PIN_LIMIT,
    SIDEBAR_SECTIONS_LIMIT,
    SIDEBAR_SECTION_NAME_LIMIT,
)
from .domain import DesiredState, is_valid_agent_key
from .errors import ExportError, PlanError
from .filesystem import is_regular_directory, is_regular_file, read_utf8_text
from .skills import (
    index_shared_skills,
    skill_manifest_digest,
    skill_tree_manifest,
)


def _read_plan_json(path: Path, label: str) -> Any:
    if not is_regular_file(path):
        raise PlanError(f"{label}: expected regular file at {path}")
    text = read_utf8_text(path, label)
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise PlanError(f"{label}: invalid JSON at {path}") from exc


def _require_dict(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise PlanError(f"{label}: expected JSON object")
    return value


def _require_list(value: Any, label: str) -> list[Any]:
    if not isinstance(value, list):
        raise PlanError(f"{label}: expected JSON array")
    return value


def _require_str(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise PlanError(f"{label}: expected string")
    return value


def _require_nonempty_nfc_str(value: Any, label: str) -> str:
    text = _require_str(value, label)
    if not text or not text.strip():
        raise PlanError(f"{label}: expected non-empty string")
    if unicodedata.normalize("NFC", text) != text:
        raise PlanError(f"{label}: expected NFC-normalized string")
    return text


def _require_bool(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise PlanError(f"{label}: expected boolean")
    return value


def _require_number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PlanError(f"{label}: expected number")
    return float(value)


def _validate_context_compaction_tokens(value: Any, label: str) -> int | None:
    if value is None:
        return None
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < CONTEXT_COMPACTION_SIZE_MIN_TOKENS
        or value > CONTEXT_COMPACTION_SIZE_MAX_TOKENS
    ):
        raise PlanError(
            f"{label}: expected null or integer between "
            f"{CONTEXT_COMPACTION_SIZE_MIN_TOKENS} and {CONTEXT_COMPACTION_SIZE_MAX_TOKENS}"
        )
    return value


def normalize_routine(routine: dict[str, Any], *, is_agent: bool) -> dict[str, Any]:
    normalized: dict[str, Any] = {
        "key": str(routine["key"]),
        "name": unicodedata.normalize("NFC", str(routine.get("name", ""))),
        "instruction": str(routine.get("instruction", "")),
        "active": bool(routine.get("active", True)),
        "timezone": str(routine.get("timezone", "UTC")),
        "schedule": copy.deepcopy(routine.get("schedule", {})),
        "limitPolicy": str(routine.get("limitPolicy", "wait")),
        "missedPolicy": str(routine.get("missedPolicy", "skip")),
    }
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
    one_time = sorted(
        (
            normalize_routine(r, is_agent=True)
            for r in agent.get("oneTimeRoutines", [])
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
    normalized["oneTimeRoutines"] = one_time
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
    one_time = sorted(
        (
            normalize_routine(r, is_agent=False)
            for r in channel.get("oneTimeRoutines", [])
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
        "oneTimeRoutines": one_time,
    }
    if "isolated" in channel and channel["isolated"] is not None:
        normalized["isolated"] = channel["isolated"]
    if channel.get("icon"):
        normalized["icon"] = channel["icon"]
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
    merged = copy.deepcopy(DEFAULT_SERVER_PREFERENCES)
    has_legacy_claude = "claudeCompactWindow" in server
    explicit_claude_in_sizes = False
    compaction_by_provider: dict[str, int | None] = {}
    for key, value in server.items():
        if key not in DEFAULT_SERVER_PREFERENCES and key != "claudeCompactWindow":
            raise PlanError(f"server.json: unknown preference key {key!r}")
        if key == "claudeCompactWindow":
            continue
        if key == "modelVisibility":
            if not isinstance(value, list):
                raise PlanError("server.json.modelVisibility: expected JSON array")
            entries: list[dict[str, Any]] = []
            for item in value:
                entry = _require_dict(item, "server.json.modelVisibility[]")
                provider = _require_nonempty_nfc_str(
                    entry.get("provider"),
                    "server.json.modelVisibility[].provider",
                )
                hidden = sorted(
                    {
                        _require_str(model_id, "server.json.modelVisibility[].hidden[]")
                        for model_id in _require_list(
                            entry.get("hidden"),
                            "server.json.modelVisibility[].hidden",
                        )
                    }
                )
                if hidden:
                    entries.append({"provider": provider, "hidden": hidden})
            entries.sort(key=lambda item: str(item["provider"]))
            merged[key] = entries
        elif key == "contextCompactionSizes":
            if not isinstance(value, list):
                raise PlanError("server.json.contextCompactionSizes: expected JSON array")
            seen_providers: set[str] = set()
            for item in value:
                entry = _require_dict(item, "server.json.contextCompactionSizes[]")
                if set(entry.keys()) != {"provider", "tokens"}:
                    raise PlanError(
                        "server.json.contextCompactionSizes[]: expected exact keys 'provider' and 'tokens'"
                    )
                provider = _require_str(
                    entry["provider"],
                    "server.json.contextCompactionSizes[].provider",
                )
                if provider not in CONTEXT_COMPACTION_SIZE_PROVIDER_SET:
                    raise PlanError(
                        f"server.json.contextCompactionSizes: unknown provider {provider!r}"
                    )
                if provider in seen_providers:
                    raise PlanError(
                        f"server.json.contextCompactionSizes: duplicate provider {provider!r}"
                    )
                seen_providers.add(provider)
                tokens = _validate_context_compaction_tokens(
                    entry["tokens"],
                    f"server.json.contextCompactionSizes[{provider!r}].tokens",
                )
                if provider == "claude":
                    explicit_claude_in_sizes = True
                if tokens != DEFAULT_CONTEXT_COMPACTION_SIZE:
                    compaction_by_provider[provider] = tokens
        elif isinstance(DEFAULT_SERVER_PREFERENCES[key], dict):
            if not isinstance(value, dict):
                raise PlanError(f"server.json.{key}: expected JSON object")
            merged[key] = {**merged[key], **copy.deepcopy(value)}
        else:
            merged[key] = copy.deepcopy(value)
    if has_legacy_claude:
        legacy_claude = _validate_context_compaction_tokens(
            server["claudeCompactWindow"],
            "server.json.claudeCompactWindow",
        )
        if explicit_claude_in_sizes:
            raise PlanError(
                "server.json: cannot set both claudeCompactWindow and contextCompactionSizes entry for 'claude'"
            )
        if legacy_claude != DEFAULT_CONTEXT_COMPACTION_SIZE:
            compaction_by_provider["claude"] = legacy_claude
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


def _validate_routines(
    routines: Any,
    label: str,
    seen_keys: set[str],
    *,
    is_agent: bool,
) -> list[dict[str, Any]]:
    items = _require_list(routines, label)
    validated: list[dict[str, Any]] = []
    for index, raw in enumerate(items):
        entry_label = f"{label}[{index}]"
        entry = _require_dict(raw, entry_label)
        r_key = _require_nonempty_nfc_str(entry.get("key"), f"{entry_label}.key")
        if r_key in seen_keys:
            raise PlanError(f"{label}: duplicate routine key {r_key!r}")
        seen_keys.add(r_key)
        _require_str(entry.get("name", ""), f"{entry_label}.name")
        _require_str(entry.get("instruction", ""), f"{entry_label}.instruction")
        if "active" in entry:
            _require_bool(entry["active"], f"{entry_label}.active")
        _require_nonempty_nfc_str(entry.get("timezone"), f"{entry_label}.timezone")
        schedule = _require_dict(entry.get("schedule"), f"{entry_label}.schedule")
        _require_nonempty_nfc_str(schedule.get("kind"), f"{entry_label}.schedule.kind")
        if "limitPolicy" in entry and entry["limitPolicy"] not in {"wait", "skip"}:
            raise PlanError(f"{entry_label}.limitPolicy: unsupported value")
        if "missedPolicy" in entry and entry["missedPolicy"] not in {"skip", "run-once"}:
            raise PlanError(f"{entry_label}.missedPolicy: unsupported value")
        if is_agent and "runIn" in entry and entry["runIn"] not in {"chat", "thread"}:
            raise PlanError(f"{entry_label}.runIn: unsupported value")
        validated.append(copy.deepcopy(entry))
    return validated


def load_desired_state(config_dir: Path) -> DesiredState:
    resolved_dir = config_dir.resolve()
    if not is_regular_directory(resolved_dir):
        raise PlanError(f"configuration directory not found: {resolved_dir}")
    legacy_agents_path = resolved_dir / LEGACY_AGENTS_FILENAME
    if legacy_agents_path.exists() or legacy_agents_path.is_symlink():
        raise PlanError(
            "legacy agents.json is not supported; migrate agents to "
            "agents/<slug>/metadata.json and remove agents.json"
        )
    for filename in MANAGED_EXPORT_FILES:
        if not is_regular_file(resolved_dir / filename):
            raise PlanError(f"missing required configuration file: {resolved_dir / filename}")
    agents_root = resolved_dir / AGENTS_DIRNAME
    if not is_regular_directory(agents_root):
        raise PlanError(f"missing required agents directory: {agents_root}")

    try:
        shared_skills = index_shared_skills(resolved_dir)
    except ExportError as exc:
        raise PlanError(str(exc)) from exc

    agents: list[dict[str, Any]] = []
    agent_instructions: dict[str, str] = {}
    agent_keys_folded: set[str] = set()
    agent_key_set: set[str] = set()
    agent_routine_keys: set[str] = set()
    referenced_managed_slugs: set[str] = set()
    allowed_agent_files = {AGENT_METADATA_FILENAME, AGENT_INSTRUCTIONS_FILENAME}
    for entry in sorted(agents_root.iterdir(), key=lambda p: p.name):
        if entry.name == ".DS_Store":
            continue
        if entry.name.startswith("."):
            raise PlanError(f"agents/{entry.name}: hidden entries are not allowed in agents/")
        if entry.is_symlink() or not is_regular_directory(entry):
            raise PlanError(f"agents/{entry.name}: expected regular agent directory")
        key = entry.name
        if not is_valid_agent_key(key):
            raise PlanError(
                f"agents/{key}: agent directory name must use lowercase kebab-case"
            )
        folded = key.casefold()
        if folded in agent_keys_folded:
            raise PlanError(f"agents: duplicate key {key!r}")
        agent_keys_folded.add(folded)
        agent_key_set.add(key)

        for child in sorted(entry.iterdir(), key=lambda p: p.name):
            if child.name == ".DS_Store":
                continue
            if child.is_symlink() or not is_regular_file(child):
                raise PlanError(f"agents/{key}/{child.name}: expected regular file")
            if child.name not in allowed_agent_files:
                raise PlanError(f"agents/{key}/{child.name}: unexpected file in agent directory")

        metadata_path = entry / AGENT_METADATA_FILENAME
        label = f"agents/{key}/{AGENT_METADATA_FILENAME}"
        if not is_regular_file(metadata_path):
            raise PlanError(f"{label}: missing required metadata.json")
        raw_agent = _require_dict(_read_plan_json(metadata_path, label), label)
        if "key" in raw_agent:
            raise PlanError(
                f"{label}: omit 'key'; directory name {key!r} is the agent key"
            )
        agent = {"key": key, **copy.deepcopy(raw_agent)}

        instructions_path = entry / AGENT_INSTRUCTIONS_FILENAME
        if instructions_path.exists():
            try:
                instr_text = read_utf8_text(
                    instructions_path,
                    f"agents/{key}/{AGENT_INSTRUCTIONS_FILENAME}",
                )
            except ExportError as exc:
                raise PlanError(str(exc)) from exc
            if len(instr_text) > MAX_AGENT_INSTRUCTIONS_CHARS:
                raise PlanError(
                    f"agents/{key}/{AGENT_INSTRUCTIONS_FILENAME}: exceeds maximum length of {MAX_AGENT_INSTRUCTIONS_CHARS} characters"
                )
            if instr_text:
                agent_instructions[key] = instr_text

        _require_str(agent.get("name"), f"{label}.name")
        if "skills" in agent:
            seen_agent_skills: set[str] = set()
            for s_idx, skill_path in enumerate(_require_list(agent["skills"], f"{label}.skills")):
                ref = _require_str(skill_path, f"{label}.skills[{s_idx}]")
                if not ref:
                    raise PlanError(f"{label}.skills[{s_idx}]: expected non-empty skill reference")
                if unicodedata.normalize("NFC", ref) != ref:
                    raise PlanError(f"{label}.skills[{s_idx}]: skill name must use NFC: {ref!r}")
                if "/" in ref or "\\" in ref or ref in {".", ".."}:
                    raise PlanError(f"{label}.skills[{s_idx}]: invalid managed skill name {ref!r}")
                if ref in seen_agent_skills:
                    raise PlanError(f"{label}.skills[{s_idx}]: duplicate skill {ref!r}")
                if ref not in shared_skills:
                    raise PlanError(
                        f"{label}.skills[{s_idx}]: shared skill {ref!r} not found under skills/"
                    )
                seen_agent_skills.add(ref)
                referenced_managed_slugs.add(ref)
        if "mcpServers" in agent:
            seen_agent_mcps: set[str] = set()
            for m_idx, raw_mcp_name in enumerate(_require_list(agent["mcpServers"], f"{label}.mcpServers")):
                mcp_name = _require_nonempty_nfc_str(raw_mcp_name, f"{label}.mcpServers[{m_idx}]")
                if mcp_name in seen_agent_mcps:
                    raise PlanError(f"{label}.mcpServers[{m_idx}]: duplicate MCP server {mcp_name!r}")
                seen_agent_mcps.add(mcp_name)
        _validate_routines(
            agent.get("routines", []),
            f"{label}.routines",
            agent_routine_keys,
            is_agent=True,
        )
        if "oneTimeRoutines" in agent:
            _validate_routines(
                agent["oneTimeRoutines"],
                f"{label}.oneTimeRoutines",
                agent_routine_keys,
                is_agent=True,
            )
        prefs = _require_dict(agent.get("preferences", {}), f"{label}.preferences")
        if "pinned" in prefs:
            _require_bool(prefs["pinned"], f"{label}.preferences.pinned")
        if "apiKeyNames" in prefs:
            for k_idx, key_name in enumerate(_require_list(prefs["apiKeyNames"], f"{label}.preferences.apiKeyNames")):
                name_str = _require_str(key_name, f"{label}.preferences.apiKeyNames[{k_idx}]")
                if not API_KEY_NAME_PATTERN.match(name_str):
                    raise PlanError(f"{label}.preferences.apiKeyNames[{k_idx}]: invalid API key name {name_str!r}")
        agents.append(copy.deepcopy(agent))

    raw_channels = _require_list(
        _read_plan_json(resolved_dir / "channels.json", "channels.json"),
        "channels.json",
    )
    if len(raw_channels) > MAX_CHANNELS:
        raise PlanError(f"channels.json: exceeds maximum of {MAX_CHANNELS} channels")
    channels: list[dict[str, Any]] = []
    channel_keys_folded: set[str] = set()
    channel_key_set: set[str] = set()
    channel_routine_keys: set[str] = set()
    for index, raw_channel in enumerate(raw_channels):
        label = f"channels.json[{index}]"
        channel = _require_dict(raw_channel, label)
        key = _require_nonempty_nfc_str(channel.get("key"), f"{label}.key")
        folded = key.casefold()
        if folded in channel_keys_folded:
            raise PlanError(f"channels.json: duplicate key {key!r}")
        channel_keys_folded.add(folded)
        channel_key_set.add(key)
        _require_str(channel.get("name"), f"{label}.name")
        members = _require_list(channel.get("members"), f"{label}.members")
        if not members:
            raise PlanError(f"{label}.members: channel must have at least one member")
        for m_idx, member_key in enumerate(members):
            mk = _require_str(member_key, f"{label}.members[{m_idx}]")
            if mk not in agent_key_set:
                raise PlanError(f"{label}.members[{m_idx}]: unknown agent key {mk!r}")
        lead = channel.get("lead")
        if lead is not None:
            lead_key = _require_str(lead, f"{label}.lead")
            if lead_key not in agent_key_set:
                raise PlanError(f"{label}.lead: unknown agent key {lead_key!r}")
        _validate_routines(
            channel.get("routines", []),
            f"{label}.routines",
            channel_routine_keys,
            is_agent=False,
        )
        if "oneTimeRoutines" in channel:
            _validate_routines(
                channel["oneTimeRoutines"],
                f"{label}.oneTimeRoutines",
                channel_routine_keys,
                is_agent=False,
            )
        if "pinned" in channel:
            _require_bool(channel["pinned"], f"{label}.pinned")
        channels.append(copy.deepcopy(channel))

    pinned_total = sum(
        1 for agent in agents if agent.get("preferences", {}).get("pinned")
    ) + sum(
        1 for channel in channels if channel.get("pinned")
    )
    if pinned_total > SIDEBAR_PIN_LIMIT:
        raise PlanError(
            f"sidebar pins: exceeds maximum of {SIDEBAR_PIN_LIMIT} pinned agents and channels"
        )

    raw_mcp = _require_list(
        _read_plan_json(resolved_dir / "mcp.json", "mcp.json"),
        "mcp.json",
    )
    mcp: list[dict[str, Any]] = []
    mcp_names_folded: set[str] = set()
    mcp_allow_all_by_name: dict[str, bool] = {}
    for index, raw_server in enumerate(raw_mcp):
        label = f"mcp.json[{index}]"
        server = _require_dict(raw_server, label)
        name = _require_nonempty_nfc_str(server.get("name"), f"{label}.name")
        folded = name.casefold()
        if folded in RESERVED_MCP_SERVER_NAMES:
            raise PlanError(f"{label}.name: {name!r} is reserved by OpenBot")
        if folded in mcp_names_folded:
            raise PlanError(f"mcp.json: duplicate server name {name!r}")
        mcp_names_folded.add(folded)
        transport = _require_str(server.get("transport"), f"{label}.transport")
        if transport not in {"stdio", "http"}:
            raise PlanError(f"{label}.transport: unsupported value {transport!r}")
        _require_bool(server.get("enabled"), f"{label}.enabled")
        _require_str(server.get("command", ""), f"{label}.command")
        _require_list(server.get("args", []), f"{label}.args")
        _require_list(server.get("env", []), f"{label}.env")
        _require_list(server.get("envPassthrough", []), f"{label}.envPassthrough")
        _require_str(server.get("workingDirectory", ""), f"{label}.workingDirectory")
        _require_str(server.get("url", ""), f"{label}.url")
        _require_list(server.get("headers", []), f"{label}.headers")
        if "allowAllAgents" in server:
            _require_bool(server["allowAllAgents"], f"{label}.allowAllAgents")
        mcp_allow_all_by_name[name] = bool(server.get("allowAllAgents", False))
        mcp.append(copy.deepcopy(server))

    for agent in agents:
        key = str(agent["key"])
        for mcp_name in agent.get("mcpServers", []):
            if mcp_name not in mcp_allow_all_by_name:
                raise PlanError(
                    f"agents/{key}/{AGENT_METADATA_FILENAME}.mcpServers: unknown MCP server {mcp_name!r}"
                )
            if mcp_allow_all_by_name[mcp_name]:
                raise PlanError(
                    f"agents/{key}/{AGENT_METADATA_FILENAME}.mcpServers: {mcp_name!r} cannot be listed because mcp.json sets allowAllAgents=true"
                )

    raw_workflows = _require_list(
        _read_plan_json(resolved_dir / "workflows.json", "workflows.json"),
        "workflows.json",
    )
    if len(raw_workflows) > MAX_WORKFLOWS:
        raise PlanError(f"workflows.json: exceeds maximum of {MAX_WORKFLOWS} workflows")
    workflows: list[dict[str, Any]] = []
    workflow_titles_folded: set[str] = set()
    for index, raw_wf in enumerate(raw_workflows):
        label = f"workflows.json[{index}]"
        wf = _require_dict(raw_wf, label)
        title = _require_nonempty_nfc_str(wf.get("title"), f"{label}.title")
        if len(title) > 160:
            raise PlanError(f"{label}.title: exceeds 160 characters")
        folded = title.casefold()
        if folded in workflow_titles_folded:
            raise PlanError(f"workflows.json: duplicate workflow title {title!r}")
        workflow_titles_folded.add(folded)
        if wf.get("format") != 1:
            raise PlanError(f"{label}.format: expected 1")
        graph = _require_dict(wf.get("graph"), f"{label}.graph")
        nodes = _require_list(graph.get("nodes"), f"{label}.graph.nodes")
        _require_list(graph.get("edges"), f"{label}.graph.edges")
        _require_list(graph.get("strokes", []), f"{label}.graph.strokes")
        for n_idx, raw_node in enumerate(nodes):
            n_label = f"{label}.graph.nodes[{n_idx}]"
            node = _require_dict(raw_node, n_label)
            _require_nonempty_nfc_str(node.get("id"), f"{n_label}.id")
            _require_nonempty_nfc_str(node.get("kind"), f"{n_label}.kind")
            at = _require_dict(node.get("at"), f"{n_label}.at")
            _require_number(at.get("x"), f"{n_label}.at.x")
            _require_number(at.get("y"), f"{n_label}.at.y")
            fields = _require_dict(node.get("fields"), f"{n_label}.fields")
            if isinstance(fields.get("agentId"), str) and fields["agentId"]:
                if fields["agentId"] not in agent_key_set:
                    raise PlanError(f"{n_label}.fields.agentId: unknown agent key {fields['agentId']!r}")
            if isinstance(fields.get("channelId"), str) and fields["channelId"]:
                if fields["channelId"] not in channel_key_set:
                    raise PlanError(f"{n_label}.fields.channelId: unknown channel key {fields['channelId']!r}")
        workflows.append(copy.deepcopy(wf))

    settings = _require_dict(
        _read_plan_json(resolved_dir / "settings.json", "settings.json"),
        "settings.json",
    )
    provider_ids: set[str] = set()
    for index, raw_provider in enumerate(_require_list(settings.get("customProviders", []), "settings.json.customProviders")):
        label = f"settings.json.customProviders[{index}]"
        provider = _require_dict(raw_provider, label)
        pid = _require_nonempty_nfc_str(provider.get("id"), f"{label}.id")
        if pid in provider_ids:
            raise PlanError(f"settings.json.customProviders: duplicate id {pid!r}")
        provider_ids.add(pid)
        _require_str(provider.get("name", ""), f"{label}.name")
        _require_str(provider.get("baseUrl", ""), f"{label}.baseUrl")
        _require_list(provider.get("models", []), f"{label}.models")

    custom_agent_ids: set[str] = set()
    for index, raw_custom_agent in enumerate(_require_list(settings.get("customAgents", []), "settings.json.customAgents")):
        label = f"settings.json.customAgents[{index}]"
        ca = _require_dict(raw_custom_agent, label)
        cid = _require_nonempty_nfc_str(ca.get("id"), f"{label}.id")
        if cid in custom_agent_ids:
            raise PlanError(f"settings.json.customAgents: duplicate id {cid!r}")
        custom_agent_ids.add(cid)
        _require_str(ca.get("name", ""), f"{label}.name")
        _require_str(ca.get("command", ""), f"{label}.command")
        _require_list(ca.get("args", []), f"{label}.args")
        _require_list(ca.get("envNames", []), f"{label}.envNames")
        _require_dict(ca.get("env", {}), f"{label}.env")

    raw_sections = _require_list(
        settings.get("sidebarSections", []),
        "settings.json.sidebarSections",
    )
    if len(raw_sections) > SIDEBAR_SECTIONS_LIMIT:
        raise PlanError(
            f"settings.json.sidebarSections: exceeds maximum of {SIDEBAR_SECTIONS_LIMIT} sections"
        )
    section_names_folded: set[str] = set()
    section_names_exact: set[str] = set()
    parent_by_name: dict[str, str] = {}
    assigned_agent_keys: set[str] = set()
    assigned_channel_keys: set[str] = set()
    for index, raw_section in enumerate(raw_sections):
        label = f"settings.json.sidebarSections[{index}]"
        section = _require_dict(raw_section, label)
        sec_name = _require_nonempty_nfc_str(section.get("name"), f"{label}.name")
        if sec_name != sec_name.strip():
            raise PlanError(
                f"{label}.name: section name must not have leading or trailing whitespace"
            )
        if len(sec_name) > SIDEBAR_SECTION_NAME_LIMIT:
            raise PlanError(
                f"{label}.name: exceeds maximum length of {SIDEBAR_SECTION_NAME_LIMIT} characters"
            )
        folded = sec_name.casefold()
        if folded in section_names_folded:
            raise PlanError(f"settings.json.sidebarSections: duplicate name {sec_name!r}")
        section_names_folded.add(folded)
        section_names_exact.add(sec_name)
        if "parent" in section and section["parent"] is not None:
            parent_by_name[sec_name] = _require_nonempty_nfc_str(
                section["parent"],
                f"{label}.parent",
            )
        for ak_idx, raw_ak in enumerate(
            _require_list(section.get("agentKeys", []), f"{label}.agentKeys")
        ):
            ak = _require_str(raw_ak, f"{label}.agentKeys[{ak_idx}]")
            if ak not in agent_key_set:
                raise PlanError(f"{label}.agentKeys[{ak_idx}]: unknown agent key {ak!r}")
            if ak in assigned_agent_keys:
                raise PlanError(
                    f"{label}.agentKeys[{ak_idx}]: duplicate agent key {ak!r} in sidebarSections"
                )
            assigned_agent_keys.add(ak)
        for ck_idx, raw_ck in enumerate(
            _require_list(section.get("channelKeys", []), f"{label}.channelKeys")
        ):
            ck = _require_str(raw_ck, f"{label}.channelKeys[{ck_idx}]")
            if ck not in channel_key_set:
                raise PlanError(f"{label}.channelKeys[{ck_idx}]: unknown channel key {ck!r}")
            if ck in assigned_channel_keys:
                raise PlanError(
                    f"{label}.channelKeys[{ck_idx}]: duplicate channel key {ck!r} in sidebarSections"
                )
            assigned_channel_keys.add(ck)

    for sec_name, parent_name in parent_by_name.items():
        if parent_name not in section_names_exact:
            raise PlanError(
                f"settings.json.sidebarSections: unknown parent {parent_name!r} for {sec_name!r}"
            )
        if parent_name == sec_name:
            raise PlanError(
                f"settings.json.sidebarSections: section {sec_name!r} cannot be its own parent"
            )

    for sec_name in parent_by_name:
        visited = {sec_name}
        depth = 0
        cur: str | None = parent_by_name.get(sec_name)
        while cur is not None:
            if cur in visited:
                raise PlanError(
                    f"settings.json.sidebarSections: cycle involving {sec_name!r}"
                )
            visited.add(cur)
            depth += 1
            if depth >= SIDEBAR_MAX_FOLDER_DEPTH:
                raise PlanError(
                    f"settings.json.sidebarSections: folder {sec_name!r} exceeds maximum nesting depth of {SIDEBAR_MAX_FOLDER_DEPTH}"
                )
            cur = parent_by_name.get(cur)

    for index, raw_flow in enumerate(_require_list(settings.get("routineFlows", []), "settings.json.routineFlows")):
        label = f"settings.json.routineFlows[{index}]"
        flow = _require_dict(raw_flow, label)
        r_key = _require_nonempty_nfc_str(flow.get("routineKey"), f"{label}.routineKey")
        if r_key not in agent_routine_keys:
            raise PlanError(f"{label}.routineKey: unknown routine key {r_key!r}")
        from_key = _require_str(flow.get("fromAgentKey"), f"{label}.fromAgentKey")
        to_key = _require_str(flow.get("toAgentKey"), f"{label}.toAgentKey")
        if from_key not in agent_key_set:
            raise PlanError(f"{label}.fromAgentKey: unknown agent key {from_key!r}")
        if to_key not in agent_key_set:
            raise PlanError(f"{label}.toAgentKey: unknown agent key {to_key!r}")
        if from_key == to_key:
            raise PlanError(f"{label}: fromAgentKey and toAgentKey must differ")
        _require_str(flow.get("instruction", ""), f"{label}.instruction")

    if "routineFlowPositions" in settings:
        for index, raw_pos in enumerate(_require_list(settings["routineFlowPositions"], "settings.json.routineFlowPositions")):
            label = f"settings.json.routineFlowPositions[{index}]"
            pos = _require_dict(raw_pos, label)
            ak = _require_str(pos.get("agentKey"), f"{label}.agentKey")
            if ak not in agent_key_set:
                raise PlanError(f"{label}.agentKey: unknown agent key {ak!r}")
            node_key = _require_nonempty_nfc_str(pos.get("nodeKey"), f"{label}.nodeKey")
            if node_key.startswith("agent:") and node_key[6:] not in agent_key_set:
                raise PlanError(f"{label}.nodeKey: unknown agent key {node_key[6:]!r}")
            if node_key.startswith("routine:") and node_key[8:] not in agent_routine_keys:
                raise PlanError(f"{label}.nodeKey: unknown routine key {node_key[8:]!r}")
            _require_number(pos.get("x"), f"{label}.x")
            _require_number(pos.get("y"), f"{label}.y")

    _require_list(settings.get("cleared", []), "settings.json.cleared")

    raw_server = _require_dict(
        _read_plan_json(resolved_dir / "server.json", "server.json"),
        "server.json",
    )
    server = normalize_server_for_plan(raw_server)

    raw_vault = _require_dict(
        _read_plan_json(resolved_dir / "vault.json", "vault.json"),
        "vault.json",
    )
    if set(raw_vault.keys()) != {"logins", "cards", "contact_info", "api_keys"}:
        raise PlanError(
            "vault.json: expected exact keys logins, cards, contact_info, api_keys"
        )
    for field in ("logins", "cards", "contact_info"):
        items = _require_list(raw_vault[field], f"vault.json.{field}")
        for idx, raw_item in enumerate(items):
            entry = _require_dict(raw_item, f"vault.json.{field}[{idx}]")
            if "agents" in entry and entry["agents"] is not None:
                entry_agents = _require_list(entry["agents"], f"vault.json.{field}[{idx}].agents")
                for a_idx, ak in enumerate(entry_agents):
                    ak_str = _require_str(ak, f"vault.json.{field}[{idx}].agents[{a_idx}]")
                    if ak_str not in agent_key_set:
                        raise PlanError(f"vault.json.{field}[{idx}].agents[{a_idx}]: unknown agent key {ak_str!r}")
    raw_api_keys = _require_dict(raw_vault["api_keys"], "vault.json.api_keys")
    for k, v in raw_api_keys.items():
        name_str = _require_str(k, "vault.json.api_keys key")
        if not API_KEY_NAME_PATTERN.match(name_str):
            raise PlanError(f"vault.json.api_keys: invalid API key name {name_str!r}")
        _require_str(v, f"vault.json.api_keys[{name_str!r}]")

    for agent in agents:
        key = str(agent["key"])
        for name_str in agent.get("preferences", {}).get("apiKeyNames", []):
            if name_str not in raw_api_keys:
                raise PlanError(
                    f"agents/{key}/{AGENT_METADATA_FILENAME}.preferences.apiKeyNames: {name_str!r} is missing from vault.json api_keys"
                )

    managed_skill_digests: dict[str, str] = {}
    for slug in sorted(referenced_managed_slugs):
        try:
            managed_skill_digests[slug] = skill_manifest_digest(
                skill_tree_manifest(shared_skills[slug])
            )
        except ExportError as exc:
            raise PlanError(str(exc)) from exc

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