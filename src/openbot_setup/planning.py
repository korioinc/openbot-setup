from __future__ import annotations

import hashlib
import json
import unicodedata
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .bindings import load_binding_cache
from .constants import (
    AGENT_MEMORY_APPS,
    MAX_CHANNELS,
    MAX_WORKFLOWS,
    OPENBOT_DB_FILENAME,
    RESERVED_AGENT_IDS,
)
from .domain import (
    DesiredState,
    FieldChange,
    Operation,
    Plan,
    ResourceBinding,
    ResourceMatch,
    WebhookRoutineBinding,
    agent_memory_app_server_id,
    agent_memory_source_record_for_db,
    build_agent_memory_app_mcp_record,
    desired_agent_memory_source,
    is_webhook_routine,
)
from .errors import PlanError, raise_if_errors
from .local_state import (
    load_desired_state,
    normalize_agent_for_plan,
    normalize_channel_for_plan,
    normalize_mcp_for_plan,
    normalize_server_for_plan,
    normalize_settings_for_plan,
    normalize_vault_for_plan,
    normalize_workflow_for_plan,
)
from .openbot_db import OpenBotDatabaseSnapshot, read_database_snapshot
from .openbot_files import OpenBotFilesSnapshot, read_files_snapshot
from .safe_storage import SafeStorageResolver
from .skill_ignore import SkillIgnoreMatcher
from .skills import resolve_agent_workspace_skills
from .snapshot import build_export_snapshot


def _resolve_matches(
    desired_items: Sequence[tuple[str, str]],
    current_items: Sequence[tuple[str, str]],
    resource_type: str,
    bindings: Sequence[ResourceBinding],
    *,
    allow_id_equals_key: bool = False,
    errors: list[str] | None = None,
) -> tuple[ResourceMatch, ...]:
    collected = errors if errors is not None else []
    current_by_id = {
        remote_id: unicodedata.normalize("NFC", name)
        for remote_id, name in current_items
    }
    binding_by_key = {
        binding.key: binding
        for binding in bindings
        if binding.resource_type == resource_type
    }

    matches: list[ResourceMatch] = []
    claimed_ids: dict[str, str] = {}
    remaining_desired: list[tuple[str, str]] = []
    for local_key, desired_name in sorted(desired_items, key=lambda item: item[0]):
        binding = binding_by_key.get(local_key)
        if binding is not None and binding.remote_id in current_by_id:
            prev_key = claimed_ids.get(binding.remote_id)
            if prev_key is not None:
                collected.append(
                    f"{resource_type}: existing id {binding.remote_id!r} matched both "
                    f"{prev_key!r} and {local_key!r}"
                )
                continue
            claimed_ids[binding.remote_id] = local_key
            matches.append(
                ResourceMatch(
                    resource_type=resource_type,
                    key=local_key,
                    remote_id=binding.remote_id,
                )
            )
        else:
            remaining_desired.append((local_key, desired_name))

    unclaimed_ids_by_name: dict[str, list[str]] = {}
    unclaimed_ids_by_folded_name: dict[str, list[tuple[str, str]]] = {}
    for remote_id, raw_name in current_items:
        if remote_id in claimed_ids:
            continue
        nfc_name = unicodedata.normalize("NFC", raw_name)
        unclaimed_ids_by_name.setdefault(nfc_name, []).append(remote_id)
        unclaimed_ids_by_folded_name.setdefault(nfc_name.casefold(), []).append((remote_id, nfc_name))

    failed_desired_keys: set[str] = set()
    for local_key, desired_name in remaining_desired:
        nfc_desired_name = unicodedata.normalize("NFC", desired_name)
        matched_id: str | None = None
        if allow_id_equals_key and local_key in current_by_id and local_key not in claimed_ids:
            matched_id = local_key
        else:
            exact = [
                rid
                for rid in unclaimed_ids_by_name.get(nfc_desired_name, [])
                if rid not in claimed_ids
            ]
            if len(exact) > 1:
                collected.append(
                    f"{resource_type} {local_key!r}: desired name {nfc_desired_name!r} "
                    "matches multiple existing OpenBot entries"
                )
                failed_desired_keys.add(local_key)
                continue
            if exact:
                matched_id = exact[0]
            else:
                folded = [
                    (rid, nm)
                    for rid, nm in unclaimed_ids_by_folded_name.get(nfc_desired_name.casefold(), [])
                    if rid not in claimed_ids
                ]
                if folded:
                    collected.append(
                        f"{resource_type} {local_key!r}: desired name {nfc_desired_name!r} "
                        f"collides case-insensitively with existing {folded[0][1]!r}"
                    )
                    failed_desired_keys.add(local_key)
                    continue
        if matched_id is None:
            continue
        claimed_ids[matched_id] = local_key
        matches.append(
            ResourceMatch(
                resource_type=resource_type,
                key=local_key,
                remote_id=matched_id,
            )
        )

    match_by_key = {m.key: m.remote_id for m in matches}
    for local_key, desired_name in desired_items:
        if local_key in failed_desired_keys:
            continue
        nfc_desired_name = unicodedata.normalize("NFC", desired_name)
        matched_id = match_by_key.get(local_key)
        if matched_id is not None:
            continue
        for remote_id, current_name in current_items:
            nfc_current = unicodedata.normalize("NFC", current_name)
            if (
                nfc_current
                and nfc_current.casefold() == nfc_desired_name.casefold()
                and remote_id not in claimed_ids
            ):
                collected.append(
                    f"{resource_type} {local_key!r}: name {nfc_desired_name!r} is already "
                    f"used by unmatched id {remote_id!r}"
                )
                break

    if errors is None:
        raise_if_errors(collected, error_cls=PlanError)

    return tuple(sorted(matches, key=lambda m: (m.resource_type, m.key)))


def _agent_missing_stored_fields(raw_agent: dict[str, Any]) -> tuple[str, ...]:
    missing: list[str] = []
    if "avatarHue" not in raw_agent:
        missing.append("avatarHue")
    if "avatarUrl" not in raw_agent or (
        raw_agent["avatarUrl"] is not None and not isinstance(raw_agent["avatarUrl"], str)
    ):
        missing.append("avatarUrl")
    if not isinstance(raw_agent.get("preview"), str):
        missing.append("preview")
    if "threadId" not in raw_agent or (
        raw_agent["threadId"] is not None and not isinstance(raw_agent["threadId"], str)
    ):
        missing.append("threadId")
    if not isinstance(raw_agent.get("workspacePath"), str) or not raw_agent["workspacePath"]:
        missing.append("workspacePath")
    return tuple(sorted(missing))


def _agent_memory_source_repair_issues(
    raw_agent: dict[str, Any],
    desired_agent: dict[str, Any],
    agent_id: str,
    db: OpenBotDatabaseSnapshot,
    files: OpenBotFilesSnapshot,
) -> tuple[str, ...]:
    desired_ms = desired_agent_memory_source(desired_agent.get("preferences"))
    issues: list[str] = []
    if desired_ms is None:
        if "memorySource" in raw_agent:
            issues.append("staleMemorySource")
        for app in AGENT_MEMORY_APPS:
            stale_id = agent_memory_app_server_id(app, agent_id)
            if stale_id in db.memory_app_mcp_servers:
                issues.append(f"staleMemoryServer:{app}")
            elif stale_id in files.mcp_server_agents:
                issues.append(f"staleMemoryAccess:{app}")
        return tuple(sorted(issues))

    expected_source = agent_memory_source_record_for_db(desired_ms, agent_id)
    if raw_agent.get("memory") is False or raw_agent.get("memorySource") != expected_source:
        issues.append("memorySource")

    expected_server = build_agent_memory_app_mcp_record(desired_ms, agent_id)
    expected_server_id = str(expected_server["id"])
    actual_server = db.memory_app_mcp_servers.get(expected_server_id)
    if actual_server != expected_server:
        issues.append("memorySourceServer")

    if files.mcp_server_agents.get(expected_server_id) != frozenset():
        issues.append("memorySourceAccess")

    for app in AGENT_MEMORY_APPS:
        other_id = agent_memory_app_server_id(app, agent_id)
        if other_id == expected_server_id:
            continue
        if other_id in db.memory_app_mcp_servers:
            issues.append(f"staleMemoryServer:{app}")
        elif other_id in files.mcp_server_agents:
            issues.append(f"staleMemoryAccess:{app}")

    return tuple(sorted(issues))


def _channel_missing_stored_fields(raw_channel: dict[str, Any]) -> tuple[str, ...]:
    missing: list[str] = []
    if not isinstance(raw_channel.get("createdAt"), str) or not raw_channel["createdAt"]:
        missing.append("createdAt")
    revision = raw_channel.get("revision")
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 0:
        missing.append("revision")
    return tuple(sorted(missing))


def _dict_changes(
    before: dict[str, Any],
    after: dict[str, Any],
    *,
    sensitive_fields: frozenset[str] = frozenset(),
) -> tuple[FieldChange, ...]:
    changes: list[FieldChange] = []
    all_keys = sorted(set(before.keys()) | set(after.keys()))
    for key in all_keys:
        in_before = key in before
        in_after = key in after
        b_val = before.get(key)
        a_val = after.get(key)
        if in_before != in_after or b_val != a_val:
            changes.append(
                FieldChange(
                    field=key,
                    before=b_val,
                    after=a_val,
                    sensitive=key in sensitive_fields,
                )
            )
    return tuple(changes)


def _create_changes(
    after: dict[str, Any],
    *,
    sensitive_fields: frozenset[str] = frozenset(),
) -> tuple[FieldChange, ...]:
    return tuple(
        FieldChange(
            field=key,
            before=None,
            after=after[key],
            sensitive=key in sensitive_fields,
        )
        for key in sorted(after.keys())
    )


def _current_id_items(
    db: OpenBotDatabaseSnapshot,
    include_empty_channel_ids: frozenset[str] = frozenset(),
) -> tuple[
    list[tuple[str, str]],
    list[tuple[str, str]],
    list[tuple[str, str]],
    list[tuple[str, str]],
]:
    agent_items = [
        (str(agent["id"]), str(agent.get("name", "")))
        for agent in db.agents
        if str(agent["id"]) not in RESERVED_AGENT_IDS
    ]
    agent_id_set = {aid for aid, _ in agent_items}
    channel_items: list[tuple[str, str]] = []
    for channel in db.channels:
        cid = str(channel["id"])
        raw_members = channel.get("members", [])
        members = [
            m.get("agentId")
            for m in raw_members
            if isinstance(m, dict) and m.get("agentId") in agent_id_set
        ]
        if not members and cid not in include_empty_channel_ids:
            continue
        channel_items.append((cid, str(channel.get("name", ""))))
        if len(channel_items) >= MAX_CHANNELS:
            break
    mcp_items = [
        (server_id, str(server.get("name", "")))
        for server_id, server in zip(db.mcp_server_ids, db.mcp_servers, strict=True)
    ] if len(db.mcp_server_ids) == len(db.mcp_servers) else [
        (str(server.get("name", "")), str(server.get("name", "")))
        for server in db.mcp_servers
    ]
    wf_limit = db.workflows[:MAX_WORKFLOWS]
    wf_ids = db.workflow_ids[:len(wf_limit)]
    workflow_items = [
        (wf_id, str(wf.get("title", "")))
        for wf_id, wf in zip(wf_ids, wf_limit, strict=True)
    ] if len(db.workflow_ids) == len(db.workflows) else [
        (str(wf.get("title", "")), str(wf.get("title", "")))
        for wf in wf_limit
    ]
    return agent_items, channel_items, mcp_items, workflow_items


def _current_snapshot_bindings(
    matches: Sequence[ResourceMatch],
    agent_items: Sequence[tuple[str, str]],
    channel_items: Sequence[tuple[str, str]],
) -> tuple[ResourceBinding, ...]:
    names = {
        **{("agent", aid): name for aid, name in agent_items},
        **{("channel", cid): name for cid, name in channel_items},
    }
    return tuple(
        ResourceBinding(
            resource_type=match.resource_type,
            key=match.key,
            remote_id=match.remote_id,
            last_known_name=names.get((match.resource_type, match.remote_id), ""),
        )
        for match in matches
        if match.resource_type in {"agent", "channel"}
    )


def _resolve_webhook_routine_matches(
    owner_kind: str,
    desired_owners: Sequence[dict[str, Any]],
    owner_match_by_key: dict[str, str],
    db_routines_by_owner: dict[str, list[dict[str, Any]]],
    db_webhook_routes: dict[str, str],
    existing_webhook_bindings: Sequence[WebhookRoutineBinding],
    errors: list[str],
) -> tuple[dict[str, str], tuple[WebhookRoutineBinding, ...], tuple[WebhookRoutineBinding, ...]]:
    binding_by_key = {
        b.key: b
        for b in existing_webhook_bindings
        if b.owner_kind == owner_kind
    }
    matched_routine_ids: dict[str, str] = {}
    projection_bindings: list[WebhookRoutineBinding] = []
    plan_bindings: list[WebhookRoutineBinding] = []
    claimed_remote_ids: dict[str, str] = {}

    for owner in sorted(desired_owners, key=lambda item: str(item["key"])):
        owner_key = str(owner["key"])
        owner_id = owner_match_by_key.get(owner_key)
        if owner_id is None:
            continue
        desired_webhooks = sorted(
            (
                (str(r["key"]), unicodedata.normalize("NFC", str(r.get("name", ""))))
                for r in owner.get("routines", [])
                if is_webhook_routine(r)
            ),
            key=lambda item: item[0],
        )
        if not desired_webhooks:
            continue
        current_owner_routines = db_routines_by_owner.get(owner_id, [])
        current_webhooks = {
            str(r["key"]): unicodedata.normalize("NFC", str(r.get("name", "")))
            for r in current_owner_routines
            if is_webhook_routine(r)
        }
        current_schedules = {
            str(r["key"])
            for r in current_owner_routines
            if not is_webhook_routine(r)
        }

        remaining: list[tuple[str, str]] = []
        for local_key, desired_name in desired_webhooks:
            binding = binding_by_key.get(local_key)
            if binding is not None and binding.routine_id in current_webhooks:
                prev_key = claimed_remote_ids.get(binding.routine_id)
                if prev_key is not None:
                    errors.append(
                        f"{owner_kind} webhook routine: existing id {binding.routine_id!r} "
                        f"matched both {prev_key!r} and {local_key!r}"
                    )
                    continue
                claimed_remote_ids[binding.routine_id] = local_key
                matched_routine_ids[local_key] = binding.routine_id
                route_id = db_webhook_routes.get(binding.routine_id, binding.route_id)
                projection_bindings.append(
                    WebhookRoutineBinding(
                        owner_kind=owner_kind,
                        key=local_key,
                        owner_id=owner_id,
                        routine_id=binding.routine_id,
                        route_id=route_id,
                        last_known_name=current_webhooks[binding.routine_id],
                    )
                )
                if route_id:
                    plan_bindings.append(
                        WebhookRoutineBinding(
                            owner_kind=owner_kind,
                            key=local_key,
                            owner_id=owner_id,
                            routine_id=binding.routine_id,
                            route_id=route_id,
                            last_known_name=desired_name,
                        )
                    )
            else:
                remaining.append((local_key, desired_name))

        remaining_for_name: list[tuple[str, str]] = []
        for local_key, desired_name in remaining:
            if local_key in current_webhooks and local_key not in claimed_remote_ids:
                claimed_remote_ids[local_key] = local_key
                matched_routine_ids[local_key] = local_key
                route_id = db_webhook_routes.get(local_key, "")
                projection_bindings.append(
                    WebhookRoutineBinding(
                        owner_kind=owner_kind,
                        key=local_key,
                        owner_id=owner_id,
                        routine_id=local_key,
                        route_id=route_id,
                        last_known_name=current_webhooks[local_key],
                    )
                )
                if route_id:
                    plan_bindings.append(
                        WebhookRoutineBinding(
                            owner_kind=owner_kind,
                            key=local_key,
                            owner_id=owner_id,
                            routine_id=local_key,
                            route_id=route_id,
                            last_known_name=desired_name,
                        )
                    )
            elif local_key in current_schedules and local_key not in claimed_remote_ids:
                claimed_remote_ids[local_key] = local_key
                matched_routine_ids[local_key] = local_key
            else:
                remaining_for_name.append((local_key, desired_name))

        unclaimed_by_name: dict[str, list[str]] = {}
        unclaimed_by_folded: dict[str, list[tuple[str, str]]] = {}
        for rid, cur_name in sorted(current_webhooks.items()):
            if rid in claimed_remote_ids or not cur_name:
                continue
            unclaimed_by_name.setdefault(cur_name, []).append(rid)
            unclaimed_by_folded.setdefault(cur_name.casefold(), []).append((rid, cur_name))

        desired_folded_counts: dict[str, int] = {}
        for _, desired_name in remaining_for_name:
            if desired_name:
                folded = desired_name.casefold()
                desired_folded_counts[folded] = desired_folded_counts.get(folded, 0) + 1

        for local_key, desired_name in remaining_for_name:
            if not desired_name:
                continue
            folded_name = desired_name.casefold()
            if desired_folded_counts.get(folded_name, 0) > 1:
                if unclaimed_by_folded.get(folded_name):
                    errors.append(
                        f"{owner_kind} webhook routine {local_key!r}: desired name "
                        f"{desired_name!r} is shared by multiple unbound webhook routines"
                    )
                continue
            exact = [
                rid
                for rid in unclaimed_by_name.get(desired_name, [])
                if rid not in claimed_remote_ids
            ]
            if len(exact) > 1:
                errors.append(
                    f"{owner_kind} webhook routine {local_key!r}: desired name "
                    f"{desired_name!r} matches multiple existing OpenBot webhook routines"
                )
                continue
            if exact:
                rid = exact[0]
                claimed_remote_ids[rid] = local_key
                matched_routine_ids[local_key] = rid
                route_id = db_webhook_routes.get(rid, "")
                projection_bindings.append(
                    WebhookRoutineBinding(
                        owner_kind=owner_kind,
                        key=local_key,
                        owner_id=owner_id,
                        routine_id=rid,
                        route_id=route_id,
                        last_known_name=current_webhooks[rid],
                    )
                )
                if route_id:
                    plan_bindings.append(
                        WebhookRoutineBinding(
                            owner_kind=owner_kind,
                            key=local_key,
                            owner_id=owner_id,
                            routine_id=rid,
                            route_id=route_id,
                            last_known_name=desired_name,
                        )
                    )
                continue
            folded_matches = [
                (rid, nm)
                for rid, nm in unclaimed_by_folded.get(folded_name, [])
                if rid not in claimed_remote_ids
            ]
            if folded_matches:
                errors.append(
                    f"{owner_kind} webhook routine {local_key!r}: desired name "
                    f"{desired_name!r} collides case-insensitively with existing {folded_matches[0][1]!r}"
                )

    return (
        matched_routine_ids,
        tuple(sorted(projection_bindings, key=lambda item: (item.owner_kind, item.key))),
        tuple(sorted(plan_bindings, key=lambda item: (item.owner_kind, item.key))),
    )


def plan_openbot(
    *,
    config_dir: Path,
    openbot_data_dir: Path,
    vault_key: str | None = None,
    bindings_override: Sequence[ResourceBinding] | None = None,
    managed_skills_override: dict[str, Sequence[str]] | None = None,
    webhook_routine_bindings_override: Sequence[WebhookRoutineBinding] | None = None,
) -> Plan:
    resolved_config = config_dir.resolve()
    resolved_data_dir = openbot_data_dir.expanduser().resolve()
    desired = load_desired_state(resolved_config)
    if bindings_override is not None:
        bindings = tuple(bindings_override)
        prev_managed_skills = (
            {
                str(k): tuple(str(s) for s in v)
                for k, v in managed_skills_override.items()
            }
            if managed_skills_override is not None
            else {}
        )
        webhook_routine_bindings = tuple(webhook_routine_bindings_override or ())
    else:
        cache = load_binding_cache(
            resolved_config,
            resolved_data_dir,
        )
        bindings = cache.bindings
        prev_managed_skills = cache.managed_skills
        webhook_routine_bindings = cache.webhook_routines
    storage = SafeStorageResolver(vault_key, data_dir=resolved_data_dir)
    db = read_database_snapshot(resolved_data_dir / OPENBOT_DB_FILENAME)
    files = read_files_snapshot(resolved_data_dir, storage)

    ignore_matcher = SkillIgnoreMatcher.from_config_dir(resolved_config)
    return build_plan(
        desired=desired,
        db=db,
        files=files,
        bindings=bindings,
        openbot_dir=resolved_data_dir,
        prev_managed_skills=prev_managed_skills,
        webhook_routine_bindings=webhook_routine_bindings,
        ignore_matcher=ignore_matcher,
    )


def build_plan(
    *,
    desired: DesiredState,
    db: OpenBotDatabaseSnapshot,
    files: OpenBotFilesSnapshot,
    bindings: Sequence[ResourceBinding],
    openbot_dir: Path,
    prev_managed_skills: dict[str, tuple[str, ...]] | None = None,
    webhook_routine_bindings: Sequence[WebhookRoutineBinding] = (),
    ignore_matcher: SkillIgnoreMatcher | None = None,
) -> Plan:
    desired_channel_keys = {str(c["key"]) for c in desired.channels}
    db_channel_ids = {str(c["id"]) for c in db.channels}
    bound_channel_ids = {
        b.remote_id
        for b in bindings
        if b.resource_type == "channel" and b.key in desired_channel_keys
    }
    preserved_empty_channel_ids = frozenset(
        (desired_channel_keys | bound_channel_ids) & db_channel_ids
    )

    agent_items, channel_items, mcp_items, workflow_items = _current_id_items(
        db,
        include_empty_channel_ids=preserved_empty_channel_ids,
    )

    match_errors: list[str] = []
    agent_matches = _resolve_matches(
        [(str(a["key"]), str(a.get("name", ""))) for a in desired.agents],
        agent_items,
        "agent",
        bindings,
        errors=match_errors,
    )
    channel_matches = _resolve_matches(
        [(str(c["key"]), str(c.get("name", ""))) for c in desired.channels],
        channel_items,
        "channel",
        bindings,
        allow_id_equals_key=True,
        errors=match_errors,
    )
    mcp_matches = _resolve_matches(
        [(str(m["name"]), str(m["name"])) for m in desired.mcp],
        mcp_items,
        "mcp",
        bindings,
        errors=match_errors,
    )
    workflow_matches = _resolve_matches(
        [(str(w["title"]), str(w["title"])) for w in desired.workflows],
        workflow_items,
        "workflow",
        bindings,
        errors=match_errors,
    )
    raise_if_errors(match_errors, error_cls=PlanError)
    all_matches = (
        *agent_matches,
        *channel_matches,
        *mcp_matches,
        *workflow_matches,
    )

    agent_match_by_key = {m.key: m.remote_id for m in agent_matches}
    channel_match_by_key = {m.key: m.remote_id for m in channel_matches}
    mcp_match_by_key = {m.key: m.remote_id for m in mcp_matches}
    workflow_match_by_key = {m.key: m.remote_id for m in workflow_matches}

    webhook_match_errors: list[str] = []
    agent_webhook_routine_ids, agent_proj_webhooks, agent_plan_webhooks = (
        _resolve_webhook_routine_matches(
            "agent",
            desired.agents,
            agent_match_by_key,
            db.agent_routines,
            db.agent_webhook_routes,
            webhook_routine_bindings,
            webhook_match_errors,
        )
    )
    channel_webhook_routine_ids, channel_proj_webhooks, channel_plan_webhooks = (
        _resolve_webhook_routine_matches(
            "channel",
            desired.channels,
            channel_match_by_key,
            db.channel_routines,
            db.channel_webhook_routes,
            webhook_routine_bindings,
            webhook_match_errors,
        )
    )
    raise_if_errors(webhook_match_errors, error_cls=PlanError)
    projection_webhook_bindings = tuple(
        sorted(
            (*agent_proj_webhooks, *channel_proj_webhooks),
            key=lambda item: (item.owner_kind, item.key),
        )
    )
    plan_webhook_bindings = tuple(
        sorted(
            (*agent_plan_webhooks, *channel_plan_webhooks),
            key=lambda item: (item.owner_kind, item.key),
        )
    )

    projection_bindings = _current_snapshot_bindings(
        all_matches,
        agent_items,
        channel_items,
    )
    current_snap = build_export_snapshot(
        db,
        files,
        projection_bindings,
        existing_webhook_bindings=projection_webhook_bindings,
        include_empty_channel_ids=preserved_empty_channel_ids,
        include_workspace_skills=False,
        error_cls=PlanError,
    )

    current_agents_by_id: dict[str, dict[str, Any]] = {}
    for (aid, _), projected in zip(agent_items, current_snap.agents, strict=True):
        current_agents_by_id[aid] = projected
    current_instructions_by_key = dict(current_snap.agent_instructions)
    current_agent_instructions: dict[str, str | None] = {
        aid: current_instructions_by_key.get(str(projected["key"]))
        for aid, projected in current_agents_by_id.items()
    }
    current_channels_by_id: dict[str, dict[str, Any]] = {}
    for cid, projected in zip(current_snap.channel_ids, current_snap.channels, strict=True):
        current_channels_by_id[cid] = projected
    current_mcp_by_id: dict[str, tuple[int, dict[str, Any]]] = {}
    for pos, ((mid, _), projected) in enumerate(zip(mcp_items, current_snap.mcp, strict=True)):
        current_mcp_by_id[mid] = (pos, projected)
    current_wf_by_id: dict[str, dict[str, Any]] = {}
    for wid, projected in zip(current_snap.workflow_ids, current_snap.workflows, strict=True):
        current_wf_by_id[wid] = projected

    operations: list[Operation] = []

    current_server = normalize_server_for_plan(current_snap.server)
    server_changes = _dict_changes(current_server, desired.server)
    if server_changes:
        operations.append(
            Operation(
                phase=0,
                action="update",
                resource_type="server",
                key="server",
                name="server",
                remote_id="server",
                changes=server_changes,
                desired=desired.server,
            )
        )

    raw_agent_by_id = {
        str(a["id"]): a
        for a in db.agents
        if str(a["id"]) not in RESERVED_AGENT_IDS
    }
    raw_channel_by_id = {str(c["id"]): c for c in db.channels}
    desired_skill_digest_map = dict(desired.managed_skill_digests)
    shared_skill_paths = {slug: Path(path) for slug, path in desired.shared_skill_paths}
    desired_instructions = dict(desired.agent_instructions)
    prev_managed = prev_managed_skills or {}
    current_agent_skills: dict[str, dict[str, str]] = {}
    agent_repair_fields: dict[str, list[str]] = {}
    channel_repair_fields: dict[str, list[str]] = {}
    desired_agent_norms: dict[str, dict[str, Any]] = {}
    desired_managed_by_agent: dict[str, tuple[str, ...]] = {}
    matched_agent_ids: set[str] = set()
    workspace_skill_errors: list[str] = []
    for agent in desired.agents:
        key = str(agent["key"])
        name = unicodedata.normalize("NFC", str(agent.get("name", "")))
        desired_slugs = tuple(
            sorted(
                str(ref)
                for ref in agent.get("skills", [])
                if isinstance(ref, str)
            )
        )
        if desired_slugs:
            desired_managed_by_agent[key] = desired_slugs
        desired_managed_map = {slug: desired_skill_digest_map[slug] for slug in desired_slugs}
        remote_id = agent_match_by_key.get(key)
        if remote_id is None:
            desired_norm = normalize_agent_for_plan(
                agent,
                managed_skill_digests=desired_managed_map,
                instructions=desired_instructions.get(key),
            )
            desired_agent_norms[key] = desired_norm
            operations.append(
                Operation(
                    phase=10,
                    action="create",
                    resource_type="agent",
                    key=key,
                    name=name or key,
                    remote_id=None,
                    changes=_create_changes(
                        desired_norm,
                        sensitive_fields=frozenset({"description"}),
                    ),
                    desired=agent,
                )
            )
            continue
        matched_agent_ids.add(remote_id)
        workspace_path = raw_agent_by_id[remote_id].get("workspacePath")
        projected_key = str(current_agents_by_id[remote_id]["key"])
        agent_prev_managed = set(prev_managed.get(key, ())) | set(prev_managed.get(projected_key, ()))
        try:
            current_skills, desired_skills = resolve_agent_workspace_skills(
                workspace_path if isinstance(workspace_path, str) else None,
                managed_desired_digests=desired_managed_map,
                prev_managed_slugs=agent_prev_managed,
                ignore_matcher=ignore_matcher,
                shared_skill_paths=shared_skill_paths,
            )
        except PlanError as exc:
            workspace_skill_errors.extend(exc.errors)
            continue
        current_agent_skills[remote_id] = current_skills
        cur_instr = current_agent_instructions.get(remote_id)
        desired_norm = normalize_agent_for_plan(
            agent,
            managed_skill_digests=desired_skills,
            instructions=desired_instructions.get(key),
        )
        current_norm = normalize_agent_for_plan(
            current_agents_by_id[remote_id],
            managed_skill_digests=current_skills,
            instructions=cur_instr,
        )
        desired_agent_norms[key] = desired_norm
        changes = list(
            _dict_changes(
                current_norm,
                desired_norm,
                sensitive_fields=frozenset({"description"}),
            )
        )
        missing_stored = _agent_missing_stored_fields(raw_agent_by_id[remote_id])
        if missing_stored:
            agent_repair_fields[remote_id] = list(missing_stored)
            changes.append(
                FieldChange(
                    field="storedProfile",
                    before=f"missing {','.join(missing_stored)}",
                    after="valid",
                )
            )
        memory_source_issues = _agent_memory_source_repair_issues(
            raw_agent_by_id[remote_id],
            agent,
            remote_id,
            db,
            files,
        )
        if memory_source_issues and not any(c.field == "preferences" for c in changes):
            agent_repair_fields.setdefault(remote_id, []).extend(
                f"memorySource:{issue}" for issue in memory_source_issues
            )
            changes.append(
                FieldChange(
                    field="memorySourceStorage",
                    before=f"invalid ({','.join(memory_source_issues)})",
                    after="valid",
                )
            )
        if changes:
            operations.append(
                Operation(
                    phase=10,
                    action="update",
                    resource_type="agent",
                    key=key,
                    name=name or key,
                    remote_id=remote_id,
                    changes=tuple(changes),
                    desired=agent,
                )
            )
    raise_if_errors(workspace_skill_errors, error_cls=PlanError)

    matched_channel_ids: set[str] = set()
    for channel in desired.channels:
        key = str(channel["key"])
        name = unicodedata.normalize("NFC", str(channel.get("name", "")))
        desired_norm = normalize_channel_for_plan(channel)
        remote_id = channel_match_by_key.get(key)
        if remote_id is None:
            operations.append(
                Operation(
                    phase=20,
                    action="create",
                    resource_type="channel",
                    key=key,
                    name=name or key,
                    remote_id=None,
                    changes=_create_changes(
                        desired_norm,
                        sensitive_fields=frozenset({"instructions"}),
                    ),
                    desired=channel,
                )
            )
            continue
        matched_channel_ids.add(remote_id)
        current_norm = normalize_channel_for_plan(current_channels_by_id[remote_id])
        changes = list(
            _dict_changes(
                current_norm,
                desired_norm,
                sensitive_fields=frozenset({"instructions"}),
            )
        )
        missing_stored = _channel_missing_stored_fields(raw_channel_by_id[remote_id])
        if missing_stored:
            channel_repair_fields[remote_id] = list(missing_stored)
            changes.append(
                FieldChange(
                    field="storedChannel",
                    before=f"missing {','.join(missing_stored)}",
                    after="valid",
                )
            )
        if changes:
            operations.append(
                Operation(
                    phase=20,
                    action="update",
                    resource_type="channel",
                    key=key,
                    name=name or key,
                    remote_id=remote_id,
                    changes=tuple(changes),
                    desired=channel,
                )
            )

    matched_mcp_ids: set[str] = set()
    for pos, server in enumerate(desired.mcp):
        name = unicodedata.normalize("NFC", str(server["name"]))
        desired_norm = normalize_mcp_for_plan(server, pos)
        remote_id = mcp_match_by_key.get(name)
        if remote_id is None:
            operations.append(
                Operation(
                    phase=30,
                    action="create",
                    resource_type="mcp",
                    key=name,
                    name=name,
                    remote_id=None,
                    changes=_create_changes(
                        desired_norm,
                        sensitive_fields=frozenset({"env", "headers"}),
                    ),
                    desired=server,
                )
            )
            continue
        matched_mcp_ids.add(remote_id)
        cur_pos, cur_entry = current_mcp_by_id[remote_id]
        current_norm = normalize_mcp_for_plan(cur_entry, cur_pos)
        changes = _dict_changes(
            current_norm,
            desired_norm,
            sensitive_fields=frozenset({"env", "headers"}),
        )
        if changes:
            operations.append(
                Operation(
                    phase=30,
                    action="update",
                    resource_type="mcp",
                    key=name,
                    name=name,
                    remote_id=remote_id,
                    changes=changes,
                    desired=server,
                )
            )

    matched_workflow_ids: set[str] = set()
    for wf in desired.workflows:
        title = unicodedata.normalize("NFC", str(wf["title"]))
        desired_norm = normalize_workflow_for_plan(wf)
        remote_id = workflow_match_by_key.get(title)
        if remote_id is None:
            operations.append(
                Operation(
                    phase=40,
                    action="create",
                    resource_type="workflow",
                    key=title,
                    name=title,
                    remote_id=None,
                    changes=_create_changes(desired_norm),
                    desired=wf,
                )
            )
            continue
        matched_workflow_ids.add(remote_id)
        current_norm = normalize_workflow_for_plan(current_wf_by_id[remote_id])
        changes = _dict_changes(current_norm, desired_norm)
        if changes:
            operations.append(
                Operation(
                    phase=40,
                    action="update",
                    resource_type="workflow",
                    key=title,
                    name=title,
                    remote_id=remote_id,
                    changes=changes,
                    desired=wf,
                )
            )

    current_settings = normalize_settings_for_plan(current_snap.settings)
    desired_settings = normalize_settings_for_plan(desired.settings)
    settings_changes = list(
        _dict_changes(
            current_settings,
            desired_settings,
            sensitive_fields=frozenset({"customProviders", "customAgents"}),
        )
    )
    if files.sidebar_layout_issues:
        settings_changes.append(
            FieldChange(
                field="sidebarLayout",
                before=f"invalid ({','.join(files.sidebar_layout_issues)})",
                after="valid",
            )
        )
    if settings_changes:
        operations.append(
            Operation(
                phase=50,
                action="update",
                resource_type="settings",
                key="settings",
                name="settings",
                remote_id="settings",
                changes=tuple(settings_changes),
                desired=desired.settings,
            )
        )

    current_vault = normalize_vault_for_plan(current_snap.vault)
    desired_vault = normalize_vault_for_plan(desired.vault)
    vault_changes = list(
        _dict_changes(
            current_vault,
            desired_vault,
            sensitive_fields=frozenset({"logins", "cards", "contact_info", "api_keys"}),
        )
    )
    unscoped_api_keys = sorted(
        {
            str(item["name"])
            for item in files.vault_api_keys
            if not isinstance(item.get("agents"), list)
        }
    )
    if unscoped_api_keys:
        vault_changes.append(
            FieldChange(
                field="unscopedApiKeys",
                before=unscoped_api_keys,
                after=[],
            )
        )
    if vault_changes:
        operations.append(
            Operation(
                phase=60,
                action="update",
                resource_type="vault",
                key="vault",
                name="vault",
                remote_id="vault",
                changes=tuple(vault_changes),
                desired=desired.vault,
            )
        )

    for wid, w_title in workflow_items:
        if wid not in matched_workflow_ids:
            operations.append(
                Operation(
                    phase=70,
                    action="delete",
                    resource_type="workflow",
                    key=w_title,
                    name=w_title,
                    remote_id=wid,
                    destructive=True,
                )
            )

    for mid, m_name in mcp_items:
        if mid not in matched_mcp_ids:
            operations.append(
                Operation(
                    phase=71,
                    action="delete",
                    resource_type="mcp",
                    key=m_name,
                    name=m_name,
                    remote_id=mid,
                    destructive=True,
                )
            )

    for cid, c_name in channel_items:
        if cid not in matched_channel_ids:
            operations.append(
                Operation(
                    phase=72,
                    action="delete",
                    resource_type="channel",
                    key=cid,
                    name=c_name or cid,
                    remote_id=cid,
                    destructive=True,
                )
            )

    for aid, a_name in agent_items:
        if aid not in matched_agent_ids:
            operations.append(
                Operation(
                    phase=73,
                    action="delete",
                    resource_type="agent",
                    key=aid,
                    name=a_name or aid,
                    remote_id=aid,
                    destructive=True,
                )
            )

    operations.sort(
        key=lambda op: (op.phase, unicodedata.normalize("NFC", op.name), op.remote_id or "")
    )

    desired_name_lookup: dict[tuple[str, str], str] = {
        **{("agent", str(a["key"])): unicodedata.normalize("NFC", str(a.get("name", ""))) for a in desired.agents},
        **{("channel", str(c["key"])): unicodedata.normalize("NFC", str(c.get("name", ""))) for c in desired.channels},
        **{("mcp", str(m["name"])): unicodedata.normalize("NFC", str(m["name"])) for m in desired.mcp},
        **{("workflow", str(w["title"])): unicodedata.normalize("NFC", str(w["title"])) for w in desired.workflows},
    }
    plan_bindings = tuple(
        sorted(
            (
                ResourceBinding(
                    resource_type=match.resource_type,
                    key=match.key,
                    remote_id=match.remote_id,
                    last_known_name=desired_name_lookup[(match.resource_type, match.key)],
                )
                for match in all_matches
            ),
            key=lambda b: (b.resource_type, b.key),
        )
    )

    local_payload = {
        "agents": sorted(
            (
                {
                    "key": str(a["key"]),
                    **desired_agent_norms[str(a["key"])],
                }
                for a in desired.agents
            ),
            key=lambda item: str(item["key"]),
        ),
        "channels": sorted(
            (
                {"key": str(c["key"]), **normalize_channel_for_plan(c)}
                for c in desired.channels
            ),
            key=lambda item: str(item["key"]),
        ),
        "mcp": [
            normalize_mcp_for_plan(m, idx)
            for idx, m in enumerate(desired.mcp)
        ],
        "workflows": sorted(
            (
                normalize_workflow_for_plan(w)
                for w in desired.workflows
            ),
            key=lambda item: str(item["title"]),
        ),
        "settings": desired_settings,
        "server": desired.server,
        "vault": desired_vault,
    }
    local_fingerprint = hashlib.sha256(
        json.dumps(local_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    remote_payload = {
        "agents": sorted(
            (
                {
                    "key": a["key"],
                    **normalize_agent_for_plan(
                        a,
                        managed_skill_digests=current_agent_skills.get(aid, {}),
                        instructions=current_agent_instructions.get(aid),
                    ),
                    **({"_repair": agent_repair_fields[aid]} if aid in agent_repair_fields else {}),
                }
                for (aid, _), a in zip(agent_items, current_snap.agents, strict=True)
            ),
            key=lambda item: str(item["key"]),
        ),
        "channels": sorted(
            (
                {
                    "key": c["key"],
                    **normalize_channel_for_plan(c),
                    **({"_repair": channel_repair_fields[cid]} if cid in channel_repair_fields else {}),
                }
                for cid, c in zip(current_snap.channel_ids, current_snap.channels, strict=True)
            ),
            key=lambda item: str(item["key"]),
        ),
        "mcp": [
            normalize_mcp_for_plan(m, idx)
            for idx, m in enumerate(current_snap.mcp)
        ],
        "workflows": sorted(
            (
                normalize_workflow_for_plan(w)
                for w in current_snap.workflows
            ),
            key=lambda item: str(item["title"]),
        ),
        "settings": {
            **current_settings,
            **(
                {"_sidebarLayoutRepair": list(files.sidebar_layout_issues)}
                if files.sidebar_layout_issues
                else {}
            ),
        },
        "server": current_server,
        "vault": {
            **current_vault,
            **({"_unscopedApiKeys": unscoped_api_keys} if unscoped_api_keys else {}),
        },
    }
    remote_fingerprint = hashlib.sha256(
        json.dumps(remote_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    return Plan(
        openbot_dir=openbot_dir.expanduser().resolve().as_posix(),
        local_fingerprint=local_fingerprint,
        remote_fingerprint=remote_fingerprint,
        bindings=plan_bindings,
        matches=tuple(sorted(all_matches, key=lambda m: (m.resource_type, m.key))),
        operations=tuple(operations),
        agent_ids=tuple(sorted(agent_match_by_key.items())),
        channel_ids=tuple(sorted(channel_match_by_key.items())),
        mcp_ids=tuple(sorted(mcp_match_by_key.items())),
        workflow_ids=tuple(sorted(workflow_match_by_key.items())),
        managed_skills=tuple(sorted(desired_managed_by_agent.items())),
        webhook_routine_bindings=plan_webhook_bindings,
        agent_webhook_routine_ids=tuple(sorted(agent_webhook_routine_ids.items())),
        channel_webhook_routine_ids=tuple(sorted(channel_webhook_routine_ids.items())),
    )