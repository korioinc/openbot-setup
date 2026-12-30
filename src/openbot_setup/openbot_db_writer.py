from __future__ import annotations

import copy
import json
import sqlite3
import sys
import time
import unicodedata
import uuid
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .constants import (
    DEFAULT_CHANNEL_ASSIGNMENT_LIMIT,
    DEFAULT_CHANNEL_PARALLEL_LIMIT,
    DEFAULT_CHANNEL_RETRY_RULE,
    RESERVED_AGENT_IDS,
    RUN_MARKER_FILENAME,
    RUN_MARKER_STALE_SECONDS,
    WEBHOOK_MAX_ROUTES,
)
from .context import default_agents_root
from .domain import (
    DesiredState,
    Plan,
    WebhookRoutineBinding,
    active_agent_runtime_override,
    agent_memory_source_record_for_db,
    build_agent_memory_app_mcp_record,
    canonical_webhook_config,
    desired_agent_memory_source,
    generate_webhook_secret,
    is_managed_routine,
    is_one_time_schedule,
    is_reserved_agent_memory_app_server_id,
    is_valid_channel_assignment_limit,
    is_valid_channel_parallel_limit,
    is_webhook_routine,
    normalize_channel_assignment_limit,
    normalize_channel_parallel_limit,
    normalize_channel_retry_rule,
    resolve_agent_runtime_defaults,
)
from .errors import ApplyError
from .filesystem import apply_ownership, ensure_directory, is_regular_file, read_json_file
from .safe_storage import SafeStorageResolver


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _running_openbot_error_message(platform: str | None = None) -> str:
    base = (
        "OpenBot appears to be running (active run marker found); "
        "quit OpenBot before running apply"
    )
    target_platform = sys.platform if platform is None else platform
    if target_platform.startswith("linux"):
        return (
            f"{base}\n"
            "Stop OpenBot on Linux first, for example:\n"
            "  sudo openbot stop\n"
            "  sudo systemctl stop openbot"
        )
    return base


def check_openbot_not_running(
    data_dir: Path,
    *,
    now_ms: int | None = None,
    platform: str | None = None,
) -> None:
    marker_path = data_dir / RUN_MARKER_FILENAME
    if not marker_path.exists() and not marker_path.is_symlink():
        return
    if not is_regular_file(marker_path):
        raise ApplyError(f"{RUN_MARKER_FILENAME}: expected regular file at {marker_path}")
    raw = read_json_file(marker_path, RUN_MARKER_FILENAME)
    if not isinstance(raw, dict):
        return
    state = raw.get("state")
    if state not in {"running", "quitting"}:
        return
    heartbeat = raw.get("heartbeatAt")
    if isinstance(heartbeat, bool) or not isinstance(heartbeat, (int, float)):
        return
    current_ms = int(time.time() * 1000) if now_ms is None else now_ms
    age_ms = current_ms - int(heartbeat)
    if age_ms <= RUN_MARKER_STALE_SECONDS * 1000:
        raise ApplyError(_running_openbot_error_message(platform))


def _existing_tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {str(row[0]) for row in rows}


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {str(row[1]) for row in rows}


def _placeholders(count: int) -> str:
    return ", ".join("?" for _ in range(count))


def _decode_trigger_schedule(raw: Any, label: str) -> dict[str, Any]:
    if not isinstance(raw, str):
        raise ApplyError(f"{label}: expected JSON string")
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ApplyError(f"{label}: invalid JSON") from exc
    if not isinstance(parsed, dict):
        raise ApplyError(f"{label}: expected JSON object")
    return parsed


def _apply_desired_agent_fields(
    desired_agent: dict[str, Any],
    existing_agent: dict[str, Any] | None,
    agent_id: str,
    workspace_path: str,
    now_iso: str,
) -> dict[str, Any]:
    existing_provider = existing_agent.get("provider") if existing_agent is not None else None
    active_override = (
        active_agent_runtime_override(existing_agent) if existing_agent is not None else None
    )
    effective_existing = (
        resolve_agent_runtime_defaults(existing_agent) if existing_agent is not None else None
    )
    record = copy.deepcopy(existing_agent) if existing_agent is not None else {"id": agent_id}
    record["id"] = agent_id
    record["name"] = str(desired_agent.get("name", ""))
    record["title"] = str(desired_agent.get("title", ""))
    record["description"] = str(desired_agent.get("description", ""))
    record["avatarSeed"] = str(desired_agent.get("avatarSeed", ""))
    record["avatarHue"] = desired_agent.get("avatarHue")

    for opt_key in ("avatarColor", "chatColor", "liveVoice", "spokenVoice", "busyMessageMode"):
        if desired_agent.get(opt_key):
            record[opt_key] = desired_agent[opt_key]
        else:
            record.pop(opt_key, None)

    for nullable_key in ("provider", "model", "reasoningEffort"):
        if desired_agent.get(nullable_key) is not None:
            record[nullable_key] = desired_agent[nullable_key]
        else:
            record.pop(nullable_key, None)

    record["notifications"] = bool(desired_agent.get("notifications", True))
    if desired_agent.get("taskLimit") is not None:
        record["taskLimit"] = desired_agent["taskLimit"]
    else:
        record.pop("taskLimit", None)

    prefs = desired_agent.get("preferences")
    prefs = prefs if isinstance(prefs, dict) else {}
    if prefs.get("access"):
        record["access"] = prefs["access"]
    else:
        record.pop("access", None)
    for pref_key in (
        "computerUse",
        "allowAutomation",
        "allowNewChat",
        "quickAcknowledgement",
        "fastMode",
        "backupModels",
    ):
        if pref_key in prefs and prefs[pref_key] is not None:
            record[pref_key] = copy.deepcopy(prefs[pref_key])
        else:
            record.pop(pref_key, None)

    if prefs.get("memory") is False:
        record["memory"] = False
        record.pop("memorySource", None)
    else:
        memory_source = desired_agent_memory_source(prefs)
        if memory_source is not None:
            record["memory"] = True
            record["memorySource"] = agent_memory_source_record_for_db(
                memory_source,
                agent_id,
            )
        else:
            record.pop("memory", None)
            record.pop("memorySource", None)

    if prefs.get("ultrafast"):
        record["ultrafast"] = True
    else:
        record.pop("ultrafast", None)

    if prefs.get("hidden"):
        record["hiddenAt"] = record.get("hiddenAt") or now_iso
    else:
        record.pop("hiddenAt", None)

    record.pop("usageLimitReturn", None)
    record.pop("pendingRuntime", None)

    if existing_agent is not None:
        target_provider = record.get("provider")
        if (
            active_override is not None
            and effective_existing is not None
            and target_provider == effective_existing.get("provider")
        ):
            restored_account = effective_existing.get("providerAccountId")
            if isinstance(restored_account, str) and restored_account.strip():
                record["providerAccountId"] = restored_account
            else:
                record.pop("providerAccountId", None)
            if target_provider != existing_provider and active_override[0] != "pendingRuntime":
                record.pop("pinnedAccountId", None)
            elif (
                "pinnedAccountId" in record
                and record["pinnedAccountId"] != (record.get("providerAccountId") or "default")
            ):
                record.pop("pinnedAccountId", None)
        elif target_provider != existing_provider:
            record.pop("providerAccountId", None)
            record.pop("pinnedAccountId", None)
        elif (
            active_override is not None
            and "pinnedAccountId" in record
            and record["pinnedAccountId"] != (record.get("providerAccountId") or "default")
        ):
            record.pop("pinnedAccountId", None)

    if "threadId" not in record or (
        record["threadId"] is not None and not isinstance(record["threadId"], str)
    ):
        record["threadId"] = None
    if not isinstance(record.get("preview"), str):
        record["preview"] = "No messages yet"
    if "avatarUrl" not in record or (
        record["avatarUrl"] is not None and not isinstance(record["avatarUrl"], str)
    ):
        record["avatarUrl"] = None
    record["workspacePath"] = record.get("workspacePath") or workspace_path
    record["updatedAt"] = now_iso
    return record


def _apply_desired_channel_fields(
    desired_channel: dict[str, Any],
    existing_channel: dict[str, Any] | None,
    channel_id: str,
    agent_ids: dict[str, str],
    now_iso: str,
) -> dict[str, Any]:
    record = copy.deepcopy(existing_channel) if existing_channel is not None else {"id": channel_id}
    record["id"] = channel_id
    record["name"] = str(desired_channel.get("name", ""))
    record["title"] = str(desired_channel.get("title", ""))
    record["instructions"] = str(desired_channel.get("instructions", ""))
    record["members"] = [
        {"agentId": agent_ids[member_key]}
        for member_key in desired_channel.get("members", [])
    ]
    lead_key = desired_channel.get("lead")
    record["leadAgentId"] = agent_ids[lead_key] if isinstance(lead_key, str) else None
    if "isolated" in desired_channel and desired_channel["isolated"] is not None:
        record["isolated"] = desired_channel["isolated"]
    else:
        record.pop("isolated", None)
    if desired_channel.get("icon"):
        record["icon"] = desired_channel["icon"]
    else:
        record.pop("icon", None)
    retry_rule = normalize_channel_retry_rule(desired_channel.get("retryRule"))
    if retry_rule is not None:
        record["retryRule"] = retry_rule
    elif (
        existing_channel is not None
        and existing_channel.get("retryRule") == DEFAULT_CHANNEL_RETRY_RULE
    ):
        record["retryRule"] = DEFAULT_CHANNEL_RETRY_RULE
    else:
        record.pop("retryRule", None)
    parallel_limit = normalize_channel_parallel_limit(desired_channel.get("parallelLimit"))
    if parallel_limit is not None:
        record["parallelLimit"] = parallel_limit
    elif (
        existing_channel is not None
        and is_valid_channel_parallel_limit(existing_channel.get("parallelLimit"))
        and existing_channel.get("parallelLimit") == DEFAULT_CHANNEL_PARALLEL_LIMIT
    ):
        record["parallelLimit"] = DEFAULT_CHANNEL_PARALLEL_LIMIT
    else:
        record.pop("parallelLimit", None)
    assignment_limit = normalize_channel_assignment_limit(desired_channel.get("assignmentLimit"))
    if assignment_limit is not None:
        record["assignmentLimit"] = assignment_limit
    elif (
        existing_channel is not None
        and is_valid_channel_assignment_limit(existing_channel.get("assignmentLimit"))
        and existing_channel.get("assignmentLimit") == DEFAULT_CHANNEL_ASSIGNMENT_LIMIT
    ):
        record["assignmentLimit"] = DEFAULT_CHANNEL_ASSIGNMENT_LIMIT
    else:
        record.pop("assignmentLimit", None)
    record["archived"] = bool(desired_channel.get("archived", False))
    existing_created = existing_channel.get("createdAt") if existing_channel is not None else None
    record["createdAt"] = (
        existing_created if isinstance(existing_created, str) and existing_created else now_iso
    )
    existing_rev = existing_channel.get("revision") if existing_channel is not None else None
    valid_existing_rev = (
        isinstance(existing_rev, int) and not isinstance(existing_rev, bool) and existing_rev >= 0
    )
    if existing_channel is None or not valid_existing_rev:
        record["revision"] = 0
    else:
        record["revision"] = existing_rev
        if record != existing_channel:
            record["revision"] = existing_rev + 1
    return record


def _record_agent_roster_event(
    conn: sqlite3.Connection,
    tables: set[str],
    final_agents: list[dict[str, Any]],
    now_iso: str,
) -> int:
    if "orchestration_events" not in tables:
        return 0
    command_id = f"openbot-setup-apply-{uuid.uuid4()}"
    event_id = str(uuid.uuid4())
    cursor = conn.execute(
        """
        INSERT INTO orchestration_events (
            event_id, command_id, aggregate_type, aggregate_id,
            event_type, occurred_at, payload_json
        ) VALUES (?, ?, 'agents', 'agents', 'agents.replaced', ?, ?)
        """,
        (event_id, command_id, now_iso, json.dumps({"agents": final_agents}, ensure_ascii=False)),
    )
    sequence = int(cursor.lastrowid or 0)
    if "orchestration_command_receipts" in tables:
        conn.execute(
            """
            INSERT INTO orchestration_command_receipts (
                command_id, accepted_at, first_sequence, last_sequence, result_json
            ) VALUES (?, ?, ?, ?, 'null')
            """,
            (command_id, now_iso, sequence, sequence),
        )
    old_rows = conn.execute(
        """
        SELECT command_id FROM orchestration_events
        WHERE aggregate_type = 'agents' AND aggregate_id = 'agents'
          AND sequence < ? AND event_type <> 'agent.model-changed'
        """,
        (sequence,),
    ).fetchall()
    old_cmd_ids = [str(row[0]) for row in old_rows if row[0] is not None]
    if old_cmd_ids:
        conn.execute(
            """
            DELETE FROM orchestration_events
            WHERE aggregate_type = 'agents' AND aggregate_id = 'agents'
              AND sequence < ? AND event_type <> 'agent.model-changed'
            """,
            (sequence,),
        )
        if "orchestration_command_receipts" in tables:
            conn.execute(
                f"DELETE FROM orchestration_command_receipts WHERE command_id IN ({_placeholders(len(old_cmd_ids))})",
                old_cmd_ids,
            )
    return sequence


def _revoke_routine_webhooks(
    conn: sqlite3.Connection,
    tables: set[str],
    owner_kind: str,
    routine_ids: Sequence[str],
    now_iso: str,
    *,
    forget: bool,
) -> None:
    webhook_table = (
        "projection_routine_webhooks"
        if owner_kind == "agent"
        else "projection_channel_routine_webhooks"
    )
    if webhook_table not in tables or not routine_ids:
        return
    for routine_id in routine_ids:
        if "projection_webhook_route_revocations" in tables:
            conn.execute(
                f"""
                INSERT OR IGNORE INTO projection_webhook_route_revocations (route_id, created_at)
                SELECT route_id, ? FROM {webhook_table} WHERE routine_id = ?
                """,
                (now_iso, routine_id),
            )
        conn.execute(f"DELETE FROM {webhook_table} WHERE routine_id = ?", (routine_id,))
        if forget and "projection_webhook_receipts" in tables:
            conn.execute(
                "DELETE FROM projection_webhook_receipts WHERE owner_kind = ? AND routine_id = ?",
                (owner_kind, routine_id),
            )


def _count_total_webhook_routes(conn: sqlite3.Connection, tables: set[str]) -> int:
    total = 0
    for table in (
        "projection_routine_webhooks",
        "projection_channel_routine_webhooks",
        "workflow_trigger_webhooks",
    ):
        if table in tables:
            row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
            if row is not None:
                total += int(row[0])
    return total


def _delete_removed_agents(
    conn: sqlite3.Connection,
    tables: set[str],
    removed_ids: list[str],
    now_iso: str,
) -> None:
    for agent_id in removed_ids:
        if "projection_agent_routines" in tables:
            owned_routine_ids = [
                str(row[0])
                for row in conn.execute(
                    "SELECT routine_id FROM projection_agent_routines WHERE agent_id = ?",
                    (agent_id,),
                ).fetchall()
            ]
            _revoke_routine_webhooks(
                conn,
                tables,
                "agent",
                owned_routine_ids,
                now_iso,
                forget=True,
            )
        for table, column in (
            ("projection_agents", "agent_id"),
            ("projection_agent_memories", "agent_id"),
            ("projection_agent_routines", "agent_id"),
            ("routine_flow_positions", "canvas_agent_id"),
        ):
            if table in tables:
                conn.execute(f"DELETE FROM {table} WHERE {column} = ?", (agent_id,))
        if "routine_flow_positions" in tables:
            conn.execute(
                "DELETE FROM routine_flow_positions WHERE node_key = ?",
                (f"agent:{agent_id}",),
            )
        if "routine_flow_links" in tables:
            conn.execute(
                "DELETE FROM routine_flow_links WHERE from_agent_id = ? OR to_agent_id = ?",
                (agent_id, agent_id),
            )
        if "routine_flow_steps" in tables:
            conn.execute("DELETE FROM routine_flow_steps WHERE agent_id = ?", (agent_id,))


def _allocate_new_routine_id(used_ids: set[str]) -> str:
    candidate = str(uuid.uuid4())
    while candidate in used_ids:
        candidate = str(uuid.uuid4())
    return candidate


def _upsert_webhook_row(
    conn: sqlite3.Connection,
    webhook_table: str,
    webhook_cols: set[str],
    owner_kind: str,
    routine_key: str,
    routine_id: str,
    webhook_cfg: dict[str, Any],
    existing_webhook: tuple[str, str, str | None] | None,
    sequence: int,
    created_at: str,
    now_iso: str,
    storage: SafeStorageResolver | None,
) -> tuple[str, bool]:
    event_type = webhook_cfg.get("eventType")
    filters_json = json.dumps(webhook_cfg.get("filters", []), ensure_ascii=False)
    if existing_webhook is not None:
        route_id = existing_webhook[0]
        set_parts = ["event_type = ?", "filters_json = ?", "updated_at = ?"]
        vals: list[Any] = [event_type, filters_json, now_iso]
        if "last_event_sequence" in webhook_cols:
            set_parts.append("last_event_sequence = ?")
            vals.append(sequence)
        vals.append(routine_id)
        conn.execute(
            f"UPDATE {webhook_table} SET {', '.join(set_parts)} WHERE routine_id = ?",
            vals,
        )
        return route_id, False

    if storage is None:
        raise ApplyError(
            f"{owner_kind} webhook routine {routine_key!r}: "
            "vault storage resolver is required to create webhook routines"
        )
    route_id = str(uuid.uuid4())
    secret = generate_webhook_secret()
    secret_ciphertext = storage.encrypt_base64(
        secret,
        f"{owner_kind} webhook routine {routine_key}",
    )
    cols = [
        "routine_id",
        "route_id",
        "event_type",
        "filters_json",
        "secret_ciphertext",
        "url",
        "created_at",
        "updated_at",
    ]
    vals = [
        routine_id,
        route_id,
        event_type,
        filters_json,
        secret_ciphertext,
        None,
        created_at,
        now_iso,
    ]
    if "last_event_sequence" in webhook_cols:
        cols.append("last_event_sequence")
        vals.append(sequence)
    conn.execute(
        f"""
        INSERT INTO {webhook_table} ({", ".join(cols)})
        VALUES ({_placeholders(len(cols))})
        """,
        vals,
    )
    return route_id, True


def _sync_agent_routines(
    conn: sqlite3.Connection,
    tables: set[str],
    desired_agents: tuple[dict[str, Any], ...],
    agent_ids: dict[str, str],
    sequence: int,
    now_iso: str,
    *,
    planned_webhook_routine_ids: dict[str, str] | None = None,
    cached_webhook_bindings: Sequence[WebhookRoutineBinding] = (),
    storage: SafeStorageResolver | None = None,
) -> tuple[set[str], dict[str, str], list[WebhookRoutineBinding], int]:
    if "projection_agent_routines" not in tables:
        return set(), {}, [], 0
    existing_routines = {
        str(row[0]): (str(row[1]), bool(row[2]))
        for row in conn.execute(
            "SELECT routine_id, agent_id, active FROM projection_agent_routines"
        ).fetchall()
    }
    has_trigger_table = "projection_routine_triggers" in tables
    has_webhook_table = "projection_routine_webhooks" in tables
    any_desired_webhook = any(
        is_webhook_routine(r)
        for desired_agent in desired_agents
        for r in desired_agent.get("routines", [])
    )
    any_desired_schedule = any(
        not is_webhook_routine(r)
        for desired_agent in desired_agents
        for r in desired_agent.get("routines", [])
    )
    if any_desired_webhook and not has_webhook_table:
        raise ApplyError("OpenBot database is missing projection_routine_webhooks table")
    if not has_trigger_table and not has_webhook_table:
        return set(existing_routines), {}, [], 0
    if any_desired_schedule and not has_trigger_table:
        raise ApplyError("OpenBot database is missing projection_routine_triggers table")

    routine_cols = _table_columns(conn, "projection_agent_routines")
    trigger_cols = _table_columns(conn, "projection_routine_triggers") if has_trigger_table else set()
    webhook_cols = _table_columns(conn, "projection_routine_webhooks") if has_webhook_table else set()

    existing_triggers: dict[str, tuple[str, str, dict[str, Any]]] = {}
    if has_trigger_table:
        for row in conn.execute(
            "SELECT routine_id, trigger_id, next_run_at, schedule_json FROM projection_routine_triggers"
        ).fetchall():
            rid = str(row[0])
            schedule = _decode_trigger_schedule(
                row[3],
                f"projection_routine_triggers[{rid}].schedule_json",
            )
            existing_triggers[rid] = (str(row[1]), str(row[2]), schedule)

    existing_webhooks: dict[str, tuple[str, str, str | None]] = {}
    if has_webhook_table:
        for row in conn.execute(
            "SELECT routine_id, route_id, secret_ciphertext, url FROM projection_routine_webhooks"
        ).fetchall():
            existing_webhooks[str(row[0])] = (
                str(row[1]),
                str(row[2]),
                str(row[3]) if row[3] is not None else None,
            )

    managed_existing_ids: set[str] = set()
    paused_recurring_owners: dict[str, str] = {}
    paused_webhook_owners: dict[str, str] = {}
    hard_unmanaged_ids: set[str] = set()
    for rid, (owner_agent_id, is_active) in existing_routines.items():
        if owner_agent_id in RESERVED_AGENT_IDS:
            hard_unmanaged_ids.add(rid)
            continue
        if rid in existing_webhooks:
            if is_active:
                managed_existing_ids.add(rid)
            else:
                paused_webhook_owners[rid] = owner_agent_id
            continue
        trigger = existing_triggers.get(rid)
        if trigger is None or is_one_time_schedule(trigger[2]):
            hard_unmanaged_ids.add(rid)
        elif is_managed_routine(trigger[2], is_active):
            managed_existing_ids.add(rid)
        else:
            paused_recurring_owners[rid] = owner_agent_id

    existing_created: dict[str, str] = {}
    if "created_at" in routine_cols:
        for row in conn.execute("SELECT routine_id, created_at FROM projection_agent_routines").fetchall():
            existing_created[str(row[0])] = str(row[1])

    planned_webhooks = planned_webhook_routine_ids or {}
    cached_by_key = {
        b.key: b for b in cached_webhook_bindings if b.owner_kind == "agent"
    }
    all_used_ids = set(existing_routines)

    desired_entries: list[tuple[str, str, str, dict[str, Any]]] = []
    desired_ids: set[str] = set()
    resolved_routine_ids: dict[str, str] = {}
    reclaimed_paused_ids: set[str] = set()
    for desired_agent in desired_agents:
        agent_id = agent_ids[str(desired_agent["key"])]
        for r in sorted(desired_agent.get("routines", []), key=lambda item: str(item["key"])):
            routine_key = str(r["key"])
            if not bool(r.get("active", True)):
                raise ApplyError(
                    f"agent routine {routine_key!r}: inactive routines are not managed by openbot-setup"
                )
            if is_webhook_routine(r):
                if routine_key in planned_webhooks:
                    routine_id = planned_webhooks[routine_key]
                else:
                    cached_binding = cached_by_key.get(routine_key)
                    if (
                        cached_binding is not None
                        and cached_binding.routine_id in paused_webhook_owners
                        and paused_webhook_owners[cached_binding.routine_id] == agent_id
                        and cached_binding.routine_id not in desired_ids
                    ):
                        routine_id = cached_binding.routine_id
                    elif routine_key in paused_webhook_owners:
                        if paused_webhook_owners[routine_key] != agent_id:
                            raise ApplyError(
                                f"agent routine {routine_key!r} collides with an unmanaged OpenBot routine"
                            )
                        routine_id = routine_key
                    elif routine_key in hard_unmanaged_ids:
                        raise ApplyError(
                            f"agent routine {routine_key!r} collides with an unmanaged OpenBot routine"
                        )
                    elif routine_key in paused_recurring_owners:
                        if paused_recurring_owners[routine_key] != agent_id:
                            raise ApplyError(
                                f"agent routine {routine_key!r} collides with an unmanaged OpenBot routine"
                            )
                        routine_id = routine_key
                    else:
                        routine_id = _allocate_new_routine_id(all_used_ids | desired_ids)
                if routine_id in hard_unmanaged_ids:
                    raise ApplyError(
                        f"agent routine {routine_key!r} collides with an unmanaged OpenBot routine"
                    )
                paused_wh_owner = paused_webhook_owners.get(routine_id)
                if paused_wh_owner is not None:
                    if paused_wh_owner != agent_id:
                        raise ApplyError(
                            f"agent routine {routine_key!r} collides with an unmanaged OpenBot routine"
                        )
                    reclaimed_paused_ids.add(routine_id)
                paused_rec_owner = paused_recurring_owners.get(routine_id)
                if paused_rec_owner is not None:
                    if paused_rec_owner != agent_id:
                        raise ApplyError(
                            f"agent routine {routine_key!r} collides with an unmanaged OpenBot routine"
                        )
                    reclaimed_paused_ids.add(routine_id)
                if routine_id in desired_ids:
                    raise ApplyError(
                        f"agent routine {routine_key!r}: duplicate target routine id {routine_id!r}"
                    )
                desired_ids.add(routine_id)
                all_used_ids.add(routine_id)
                resolved_routine_ids[routine_key] = routine_id
                desired_entries.append((agent_id, routine_key, routine_id, r))
                continue

            routine_id = routine_key
            if is_one_time_schedule(r.get("schedule")):
                raise ApplyError(
                    f"agent routine {routine_id!r}: one-time routines are not managed by openbot-setup"
                )
            if routine_id in hard_unmanaged_ids:
                raise ApplyError(
                    f"agent routine {routine_id!r} collides with an unmanaged OpenBot routine"
                )
            paused_owner = paused_recurring_owners.get(routine_id)
            if paused_owner is not None:
                if paused_owner != agent_id:
                    raise ApplyError(
                        f"agent routine {routine_id!r} collides with an unmanaged OpenBot routine"
                    )
                reclaimed_paused_ids.add(routine_id)
            paused_wh_owner = paused_webhook_owners.get(routine_id)
            if paused_wh_owner is not None:
                if paused_wh_owner != agent_id:
                    raise ApplyError(
                        f"agent routine {routine_id!r} collides with an unmanaged OpenBot routine"
                    )
                reclaimed_paused_ids.add(routine_id)
            if routine_id in desired_ids:
                raise ApplyError(
                    f"agent routine {routine_key!r}: duplicate target routine id {routine_id!r}"
                )
            desired_ids.add(routine_id)
            resolved_routine_ids[routine_key] = routine_id
            desired_entries.append((agent_id, routine_key, routine_id, r))

    for stale_id in sorted(managed_existing_ids - desired_ids):
        if stale_id in existing_webhooks:
            _revoke_routine_webhooks(
                conn,
                tables,
                "agent",
                [stale_id],
                now_iso,
                forget=True,
            )
        conn.execute("DELETE FROM projection_agent_routines WHERE routine_id = ?", (stale_id,))

    applied_webhook_bindings: list[WebhookRoutineBinding] = []
    created_webhooks = 0
    for agent_id, routine_key, routine_id, r in desired_entries:
        created_at = existing_created.get(routine_id, now_iso)
        cols = [
            "routine_id",
            "agent_id",
            "name",
            "instruction",
            "active",
            "timezone",
            "created_at",
            "updated_at",
            "limit_policy",
            "missed_policy",
            "run_in",
        ]
        vals: list[Any] = [
            routine_id,
            agent_id,
            str(r.get("name", "")),
            str(r.get("instruction", "")),
            1 if r.get("active", True) else 0,
            str(r.get("timezone", "UTC")),
            created_at,
            now_iso,
            str(r.get("limitPolicy", "wait")),
            str(r.get("missedPolicy", "skip")),
            str(r.get("runIn", "chat")),
        ]
        if "last_event_sequence" in routine_cols:
            cols.append("last_event_sequence")
            vals.append(sequence)
        update_cols = [c for c in cols if c not in {"routine_id", "created_at"}]
        assignments = ", ".join(f"{c} = excluded.{c}" for c in update_cols)
        conn.execute(
            f"""
            INSERT INTO projection_agent_routines ({", ".join(cols)})
            VALUES ({_placeholders(len(cols))})
            ON CONFLICT(routine_id) DO UPDATE SET {assignments}
            """,
            vals,
        )

        if is_webhook_routine(r):
            if has_trigger_table and routine_id in existing_triggers:
                conn.execute(
                    "DELETE FROM projection_routine_triggers WHERE routine_id = ?",
                    (routine_id,),
                )
            route_id, created = _upsert_webhook_row(
                conn,
                "projection_routine_webhooks",
                webhook_cols,
                "agent",
                routine_key,
                routine_id,
                canonical_webhook_config(r["webhook"]),
                existing_webhooks.get(routine_id),
                sequence,
                created_at,
                now_iso,
                storage,
            )
            if created:
                created_webhooks += 1
            applied_webhook_bindings.append(
                WebhookRoutineBinding(
                    owner_kind="agent",
                    key=routine_key,
                    owner_id=agent_id,
                    routine_id=routine_id,
                    route_id=route_id,
                    last_known_name=unicodedata.normalize("NFC", str(r.get("name", ""))),
                )
            )
            continue

        if routine_id in existing_webhooks:
            _revoke_routine_webhooks(
                conn,
                tables,
                "agent",
                [routine_id],
                now_iso,
                forget=False,
            )
        existing_trigger = existing_triggers.get(routine_id)
        if existing_trigger is not None:
            trigger_id, next_run_at = existing_trigger[0], existing_trigger[1]
        else:
            trigger_id, next_run_at = str(uuid.uuid4()), now_iso
        t_cols = ["trigger_id", "routine_id", "schedule_json", "next_run_at"]
        t_vals: list[Any] = [
            trigger_id,
            routine_id,
            json.dumps(r.get("schedule", {}), ensure_ascii=False),
            next_run_at,
        ]
        if "created_at" in trigger_cols:
            t_cols.append("created_at")
            t_vals.append(created_at)
        if "updated_at" in trigger_cols:
            t_cols.append("updated_at")
            t_vals.append(now_iso)
        if "last_event_sequence" in trigger_cols:
            t_cols.append("last_event_sequence")
            t_vals.append(sequence)
        t_update_cols = [c for c in t_cols if c not in {"trigger_id", "routine_id", "created_at"}]
        t_assignments = ", ".join(f"{c} = excluded.{c}" for c in t_update_cols)
        conn.execute(
            f"""
            INSERT INTO projection_routine_triggers ({", ".join(t_cols)})
            VALUES ({_placeholders(len(t_cols))})
            ON CONFLICT(routine_id) DO UPDATE SET {t_assignments}
            """,
            t_vals,
        )

    preserved_unmanaged = hard_unmanaged_ids | (
        (set(paused_recurring_owners) | set(paused_webhook_owners)) - reclaimed_paused_ids
    )
    return preserved_unmanaged, resolved_routine_ids, applied_webhook_bindings, created_webhooks


def _delete_removed_channels(
    conn: sqlite3.Connection,
    tables: set[str],
    removed_ids: list[str],
    now_iso: str,
) -> None:
    if "projection_channels" not in tables:
        return
    for channel_id in removed_ids:
        if "projection_channel_routines" in tables:
            owned_routine_ids = [
                str(row[0])
                for row in conn.execute(
                    "SELECT routine_id FROM projection_channel_routines WHERE channel_id = ?",
                    (channel_id,),
                ).fetchall()
            ]
            _revoke_routine_webhooks(
                conn,
                tables,
                "channel",
                owned_routine_ids,
                now_iso,
                forget=True,
            )
        for table in (
            "projection_channel_assignments",
            "projection_channel_tasks",
            "projection_channel_messages",
            "projection_channel_contexts",
            "projection_channel_reads",
            "projection_channel_summaries",
            "projection_channel_memories",
            "projection_channel_routines",
        ):
            if table in tables:
                conn.execute(f"DELETE FROM {table} WHERE channel_id = ?", (channel_id,))
        conn.execute("DELETE FROM projection_channels WHERE channel_id = ?", (channel_id,))


def _sync_channels_and_routines(
    conn: sqlite3.Connection,
    tables: set[str],
    desired_channels: tuple[dict[str, Any], ...],
    agent_ids: dict[str, str],
    channel_ids: dict[str, str],
    sequence: int,
    now_iso: str,
    *,
    planned_webhook_routine_ids: dict[str, str] | None = None,
    cached_webhook_bindings: Sequence[WebhookRoutineBinding] = (),
    storage: SafeStorageResolver | None = None,
) -> tuple[list[WebhookRoutineBinding], int]:
    if "projection_channels" not in tables:
        return [], 0
    existing_channels = {
        str(row[0]): json.loads(str(row[1]))
        for row in conn.execute("SELECT channel_id, channel_json FROM projection_channels").fetchall()
    }
    kept_channel_ids = set(channel_ids.values())
    removed_channel_ids = [cid for cid in existing_channels if cid not in kept_channel_ids]
    _delete_removed_channels(conn, tables, removed_channel_ids, now_iso)

    for desired_channel in sorted(desired_channels, key=lambda c: str(c["key"])):
        channel_id = channel_ids[str(desired_channel["key"])]
        existing = existing_channels.get(channel_id)
        updated = _apply_desired_channel_fields(
            desired_channel,
            existing,
            channel_id,
            agent_ids,
            now_iso,
        )
        conn.execute(
            """
            INSERT INTO projection_channels (channel_id, channel_json)
            VALUES (?, ?)
            ON CONFLICT(channel_id) DO UPDATE SET channel_json = excluded.channel_json
            """,
            (channel_id, json.dumps(updated, ensure_ascii=False)),
        )
        if "orchestration_events" in tables and existing != updated:
            command_id = f"openbot-setup-channel-{uuid.uuid4()}"
            conn.execute(
                """
                INSERT INTO orchestration_events (
                    event_id, command_id, aggregate_type, aggregate_id,
                    event_type, occurred_at, payload_json
                ) VALUES (?, ?, 'channel', ?, 'channel.changed', ?, ?)
                """,
                (
                    str(uuid.uuid4()),
                    command_id,
                    channel_id,
                    now_iso,
                    json.dumps(
                        {"channel": updated, "messages": [], "tasks": [], "assignments": []},
                        ensure_ascii=False,
                    ),
                ),
            )

    if "projection_channel_routines" not in tables:
        return [], 0

    has_trigger_table = "projection_channel_routine_triggers" in tables
    has_webhook_table = "projection_channel_routine_webhooks" in tables
    any_desired_webhook = any(
        is_webhook_routine(r)
        for desired_channel in desired_channels
        for r in desired_channel.get("routines", [])
    )
    any_desired_schedule = any(
        not is_webhook_routine(r)
        for desired_channel in desired_channels
        for r in desired_channel.get("routines", [])
    )
    if any_desired_webhook and not has_webhook_table:
        raise ApplyError(
            "OpenBot database is missing projection_channel_routine_webhooks table"
        )
    if not has_trigger_table and not has_webhook_table:
        return [], 0
    if any_desired_schedule and not has_trigger_table:
        raise ApplyError(
            "OpenBot database is missing projection_channel_routine_triggers table"
        )

    routine_cols = _table_columns(conn, "projection_channel_routines")
    trigger_cols = (
        _table_columns(conn, "projection_channel_routine_triggers")
        if has_trigger_table
        else set()
    )
    webhook_cols = (
        _table_columns(conn, "projection_channel_routine_webhooks")
        if has_webhook_table
        else set()
    )
    existing_routines = {
        str(row[0]): (str(row[1]), bool(row[2]))
        for row in conn.execute(
            "SELECT routine_id, channel_id, active FROM projection_channel_routines"
        ).fetchall()
    }
    existing_triggers: dict[str, tuple[str, str, dict[str, Any]]] = {}
    if has_trigger_table:
        for row in conn.execute(
            "SELECT routine_id, trigger_id, next_run_at, schedule_json FROM projection_channel_routine_triggers"
        ).fetchall():
            rid = str(row[0])
            schedule = _decode_trigger_schedule(
                row[3],
                f"projection_channel_routine_triggers[{rid}].schedule_json",
            )
            existing_triggers[rid] = (str(row[1]), str(row[2]), schedule)

    existing_webhooks: dict[str, tuple[str, str, str | None]] = {}
    if has_webhook_table:
        for row in conn.execute(
            "SELECT routine_id, route_id, secret_ciphertext, url FROM projection_channel_routine_webhooks"
        ).fetchall():
            existing_webhooks[str(row[0])] = (
                str(row[1]),
                str(row[2]),
                str(row[3]) if row[3] is not None else None,
            )

    managed_existing_ids: set[str] = set()
    paused_recurring_owners: dict[str, str] = {}
    paused_webhook_owners: dict[str, str] = {}
    hard_unmanaged_ids: set[str] = set()
    for rid, (owner_channel_id, is_active) in existing_routines.items():
        if rid in existing_webhooks:
            if is_active:
                managed_existing_ids.add(rid)
            else:
                paused_webhook_owners[rid] = owner_channel_id
            continue
        trigger = existing_triggers.get(rid)
        if trigger is None or is_one_time_schedule(trigger[2]):
            hard_unmanaged_ids.add(rid)
        elif is_managed_routine(trigger[2], is_active):
            managed_existing_ids.add(rid)
        else:
            paused_recurring_owners[rid] = owner_channel_id

    existing_created: dict[str, str] = {}
    if "created_at" in routine_cols:
        for row in conn.execute("SELECT routine_id, created_at FROM projection_channel_routines").fetchall():
            existing_created[str(row[0])] = str(row[1])

    planned_webhooks = planned_webhook_routine_ids or {}
    cached_by_key = {
        b.key: b for b in cached_webhook_bindings if b.owner_kind == "channel"
    }
    all_used_ids = set(existing_routines)

    desired_entries: list[tuple[str, str, str, dict[str, Any]]] = []
    desired_ids: set[str] = set()
    for desired_channel in sorted(desired_channels, key=lambda c: str(c["key"])):
        channel_id = channel_ids[str(desired_channel["key"])]
        for r in sorted(desired_channel.get("routines", []), key=lambda item: str(item["key"])):
            routine_key = str(r["key"])
            if not bool(r.get("active", True)):
                raise ApplyError(
                    f"channel routine {routine_key!r}: inactive routines are not managed by openbot-setup"
                )
            if is_webhook_routine(r):
                if routine_key in planned_webhooks:
                    routine_id = planned_webhooks[routine_key]
                else:
                    cached_binding = cached_by_key.get(routine_key)
                    if (
                        cached_binding is not None
                        and cached_binding.routine_id in paused_webhook_owners
                        and paused_webhook_owners[cached_binding.routine_id] == channel_id
                        and cached_binding.routine_id not in desired_ids
                    ):
                        routine_id = cached_binding.routine_id
                    elif routine_key in paused_webhook_owners:
                        if paused_webhook_owners[routine_key] != channel_id:
                            raise ApplyError(
                                f"channel routine {routine_key!r} collides with an unmanaged OpenBot routine"
                            )
                        routine_id = routine_key
                    elif routine_key in hard_unmanaged_ids:
                        raise ApplyError(
                            f"channel routine {routine_key!r} collides with an unmanaged OpenBot routine"
                        )
                    elif routine_key in paused_recurring_owners:
                        if paused_recurring_owners[routine_key] != channel_id:
                            raise ApplyError(
                                f"channel routine {routine_key!r} collides with an unmanaged OpenBot routine"
                            )
                        routine_id = routine_key
                    else:
                        routine_id = _allocate_new_routine_id(all_used_ids | desired_ids)
                if routine_id in hard_unmanaged_ids:
                    raise ApplyError(
                        f"channel routine {routine_key!r} collides with an unmanaged OpenBot routine"
                    )
                paused_wh_owner = paused_webhook_owners.get(routine_id)
                if paused_wh_owner is not None and paused_wh_owner != channel_id:
                    raise ApplyError(
                        f"channel routine {routine_key!r} collides with an unmanaged OpenBot routine"
                    )
                paused_rec_owner = paused_recurring_owners.get(routine_id)
                if paused_rec_owner is not None and paused_rec_owner != channel_id:
                    raise ApplyError(
                        f"channel routine {routine_key!r} collides with an unmanaged OpenBot routine"
                    )
                if routine_id in desired_ids:
                    raise ApplyError(
                        f"channel routine {routine_key!r}: duplicate target routine id {routine_id!r}"
                    )
                desired_ids.add(routine_id)
                all_used_ids.add(routine_id)
                desired_entries.append((channel_id, routine_key, routine_id, r))
                continue

            routine_id = routine_key
            if is_one_time_schedule(r.get("schedule")):
                raise ApplyError(
                    f"channel routine {routine_id!r}: one-time routines are not managed by openbot-setup"
                )
            if routine_id in hard_unmanaged_ids:
                raise ApplyError(
                    f"channel routine {routine_id!r} collides with an unmanaged OpenBot routine"
                )
            paused_owner = paused_recurring_owners.get(routine_id)
            if paused_owner is not None and paused_owner != channel_id:
                raise ApplyError(
                    f"channel routine {routine_id!r} collides with an unmanaged OpenBot routine"
                )
            paused_wh_owner = paused_webhook_owners.get(routine_id)
            if paused_wh_owner is not None and paused_wh_owner != channel_id:
                raise ApplyError(
                    f"channel routine {routine_id!r} collides with an unmanaged OpenBot routine"
                )
            if routine_id in desired_ids:
                raise ApplyError(
                    f"channel routine {routine_key!r}: duplicate target routine id {routine_id!r}"
                )
            desired_ids.add(routine_id)
            desired_entries.append((channel_id, routine_key, routine_id, r))

    for stale_id in sorted(managed_existing_ids - desired_ids):
        if stale_id in existing_webhooks:
            _revoke_routine_webhooks(
                conn,
                tables,
                "channel",
                [stale_id],
                now_iso,
                forget=True,
            )
        conn.execute(
            "DELETE FROM projection_channel_routines WHERE routine_id = ?",
            (stale_id,),
        )

    applied_webhook_bindings: list[WebhookRoutineBinding] = []
    created_webhooks = 0
    for channel_id, routine_key, routine_id, r in desired_entries:
        created_at = existing_created.get(routine_id, now_iso)
        cols = [
            "routine_id",
            "channel_id",
            "name",
            "instruction",
            "active",
            "timezone",
            "created_at",
            "updated_at",
            "limit_policy",
            "missed_policy",
        ]
        vals: list[Any] = [
            routine_id,
            channel_id,
            str(r.get("name", "")),
            str(r.get("instruction", "")),
            1 if r.get("active", True) else 0,
            str(r.get("timezone", "UTC")),
            created_at,
            now_iso,
            str(r.get("limitPolicy", "wait")),
            str(r.get("missedPolicy", "skip")),
        ]
        if "last_event_sequence" in routine_cols:
            cols.append("last_event_sequence")
            vals.append(sequence)
        update_cols = [c for c in cols if c not in {"routine_id", "created_at"}]
        assignments = ", ".join(f"{c} = excluded.{c}" for c in update_cols)
        conn.execute(
            f"""
            INSERT INTO projection_channel_routines ({", ".join(cols)})
            VALUES ({_placeholders(len(cols))})
            ON CONFLICT(routine_id) DO UPDATE SET {assignments}
            """,
            vals,
        )

        if is_webhook_routine(r):
            if has_trigger_table and routine_id in existing_triggers:
                conn.execute(
                    "DELETE FROM projection_channel_routine_triggers WHERE routine_id = ?",
                    (routine_id,),
                )
            route_id, created = _upsert_webhook_row(
                conn,
                "projection_channel_routine_webhooks",
                webhook_cols,
                "channel",
                routine_key,
                routine_id,
                canonical_webhook_config(r["webhook"]),
                existing_webhooks.get(routine_id),
                sequence,
                created_at,
                now_iso,
                storage,
            )
            if created:
                created_webhooks += 1
            applied_webhook_bindings.append(
                WebhookRoutineBinding(
                    owner_kind="channel",
                    key=routine_key,
                    owner_id=channel_id,
                    routine_id=routine_id,
                    route_id=route_id,
                    last_known_name=unicodedata.normalize("NFC", str(r.get("name", ""))),
                )
            )
            continue

        if routine_id in existing_webhooks:
            _revoke_routine_webhooks(
                conn,
                tables,
                "channel",
                [routine_id],
                now_iso,
                forget=False,
            )
        existing_trigger = existing_triggers.get(routine_id)
        if existing_trigger is not None:
            trigger_id, next_run_at = existing_trigger[0], existing_trigger[1]
        else:
            trigger_id, next_run_at = str(uuid.uuid4()), now_iso
        t_cols = ["trigger_id", "routine_id", "schedule_json", "next_run_at"]
        t_vals: list[Any] = [
            trigger_id,
            routine_id,
            json.dumps(r.get("schedule", {}), ensure_ascii=False),
            next_run_at,
        ]
        if "created_at" in trigger_cols:
            t_cols.append("created_at")
            t_vals.append(created_at)
        if "updated_at" in trigger_cols:
            t_cols.append("updated_at")
            t_vals.append(now_iso)
        if "last_event_sequence" in trigger_cols:
            t_cols.append("last_event_sequence")
            t_vals.append(sequence)
        t_update_cols = [c for c in t_cols if c not in {"trigger_id", "routine_id", "created_at"}]
        t_assignments = ", ".join(f"{c} = excluded.{c}" for c in t_update_cols)
        conn.execute(
            f"""
            INSERT INTO projection_channel_routine_triggers ({", ".join(t_cols)})
            VALUES ({_placeholders(len(t_cols))})
            ON CONFLICT(routine_id) DO UPDATE SET {t_assignments}
            """,
            t_vals,
        )

    return applied_webhook_bindings, created_webhooks


def _sync_mcp_servers(
    conn: sqlite3.Connection,
    tables: set[str],
    desired_mcp: tuple[dict[str, Any], ...],
    mcp_ids: dict[str, str],
    now_iso: str,
    desired_agents: tuple[dict[str, Any], ...] = (),
    agent_ids: dict[str, str] | None = None,
) -> None:
    if "projection_mcp_servers" not in tables:
        return
    mcp_cols = _table_columns(conn, "projection_mcp_servers")
    existing_ids = {
        str(row[0])
        for row in conn.execute("SELECT mcp_server_id FROM projection_mcp_servers").fetchall()
    }
    resolved_agent_ids = agent_ids or {}
    desired_memory_app_records: list[dict[str, Any]] = []
    for agent in sorted(desired_agents, key=lambda item: str(item["key"])):
        memory_source = desired_agent_memory_source(agent.get("preferences"))
        if memory_source is None:
            continue
        desired_memory_app_records.append(
            build_agent_memory_app_mcp_record(
                memory_source,
                resolved_agent_ids[str(agent["key"])],
            )
        )
    preserved_reserved_ids = {
        sid for sid in existing_ids if is_reserved_agent_memory_app_server_id(sid)
    }
    kept_managed_ids = set(mcp_ids.values()) | {
        str(rec["id"]) for rec in desired_memory_app_records
    }
    kept_ids = kept_managed_ids | preserved_reserved_ids
    for removed_id in existing_ids - kept_ids:
        conn.execute(
            "DELETE FROM projection_mcp_servers WHERE mcp_server_id = ?",
            (removed_id,),
        )
    for existing_id in existing_ids & kept_managed_ids:
        conn.execute(
            "UPDATE projection_mcp_servers SET name = ? WHERE mcp_server_id = ?",
            (f"__openbot_setup_tmp_{existing_id}", existing_id),
        )

    managed_rows: list[tuple[str, dict[str, Any]]] = [
        (mcp_ids[str(server["name"])], server) for server in desired_mcp
    ]
    managed_rows.extend(
        (str(record["id"]), record) for record in desired_memory_app_records
    )

    for position, (server_id, server) in enumerate(managed_rows):
        name = str(server["name"])
        cols = [
            "mcp_server_id",
            "name",
            "transport",
            "enabled",
            "command",
            "args_json",
            "env_json",
            "env_passthrough_json",
            "working_directory",
            "url",
            "headers_json",
            "position",
        ]
        vals: list[Any] = [
            server_id,
            name,
            str(server.get("transport", "stdio")),
            1 if server.get("enabled", True) else 0,
            str(server.get("command", "")),
            json.dumps(list(server.get("args", [])), ensure_ascii=False),
            json.dumps(list(server.get("env", [])), ensure_ascii=False),
            json.dumps(list(server.get("envPassthrough", [])), ensure_ascii=False),
            str(server.get("workingDirectory", "")),
            str(server.get("url", "")),
            json.dumps(list(server.get("headers", [])), ensure_ascii=False),
            position,
        ]
        if "created_at" in mcp_cols:
            cols.append("created_at")
            vals.append(now_iso)
        if "updated_at" in mcp_cols:
            cols.append("updated_at")
            vals.append(now_iso)
        update_cols = [c for c in cols if c not in {"mcp_server_id", "created_at"}]
        assignments = ", ".join(f"{c} = excluded.{c}" for c in update_cols)
        conn.execute(
            f"""
            INSERT INTO projection_mcp_servers ({", ".join(cols)})
            VALUES ({_placeholders(len(cols))})
            ON CONFLICT(mcp_server_id) DO UPDATE SET {assignments}
            """,
            vals,
        )


def _sync_routine_flows(
    conn: sqlite3.Connection,
    tables: set[str],
    settings: dict[str, Any],
    agent_ids: dict[str, str],
    agent_routine_ids: dict[str, str],
    preserved_unmanaged_routine_ids: set[str],
    now_iso: str,
) -> None:
    if "routine_flow_links" in tables:
        if preserved_unmanaged_routine_ids:
            preserved_sorted = sorted(preserved_unmanaged_routine_ids)
            conn.execute(
                f"DELETE FROM routine_flow_links WHERE routine_id NOT IN ({_placeholders(len(preserved_sorted))})",
                preserved_sorted,
            )
        else:
            conn.execute("DELETE FROM routine_flow_links")
        for flow in sorted(
            settings.get("routineFlows", []),
            key=lambda f: (str(f["routineKey"]), str(f["fromAgentKey"]), str(f["toAgentKey"])),
        ):
            routine_key = str(flow["routineKey"])
            conn.execute(
                """
                INSERT INTO routine_flow_links (
                    link_id, routine_id, from_agent_id, to_agent_id, instruction, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    str(uuid.uuid4()),
                    agent_routine_ids.get(routine_key, routine_key),
                    agent_ids[str(flow["fromAgentKey"])],
                    agent_ids[str(flow["toAgentKey"])],
                    str(flow.get("instruction", "")),
                    now_iso,
                ),
            )
    if "routine_flow_positions" in tables:
        pos_cols = _table_columns(conn, "routine_flow_positions")
        existing_positions = conn.execute(
            "SELECT canvas_agent_id, node_key FROM routine_flow_positions"
        ).fetchall()
        for row in existing_positions:
            canvas_agent_id = str(row[0])
            node_key = str(row[1])
            if canvas_agent_id in RESERVED_AGENT_IDS:
                continue
            if node_key.startswith("agent:") and node_key[6:] in RESERVED_AGENT_IDS:
                continue
            if node_key.startswith("routine:") and node_key[8:] in preserved_unmanaged_routine_ids:
                continue
            conn.execute(
                "DELETE FROM routine_flow_positions WHERE canvas_agent_id = ? AND node_key = ?",
                (canvas_agent_id, node_key),
            )
        for pos in sorted(
            settings.get("routineFlowPositions", []),
            key=lambda p: (str(p["agentKey"]), str(p["nodeKey"])),
        ):
            node_key = str(pos["nodeKey"])
            if node_key.startswith("agent:"):
                target_key = node_key[6:]
                node_key = f"agent:{agent_ids.get(target_key, target_key)}"
            elif node_key.startswith("routine:"):
                target_routine_key = node_key[8:]
                node_key = (
                    f"routine:{agent_routine_ids.get(target_routine_key, target_routine_key)}"
                )
            cols = ["canvas_agent_id", "node_key", "x", "y"]
            vals: list[Any] = [
                agent_ids[str(pos["agentKey"])],
                node_key,
                float(pos["x"]),
                float(pos["y"]),
            ]
            if "updated_at" in pos_cols:
                cols.append("updated_at")
                vals.append(now_iso)
            conn.execute(
                f"""
                INSERT INTO routine_flow_positions ({", ".join(cols)})
                VALUES ({_placeholders(len(cols))})
                """,
                vals,
            )


def _workflow_trigger_kind(node: dict[str, Any]) -> str:
    fields = node.get("fields")
    if isinstance(fields, dict):
        for candidate_key in ("kind", "trigger"):
            candidate = fields.get(candidate_key)
            if candidate in {"manual", "schedule", "webhook"}:
                return str(candidate)
    if node.get("schedule") is not None:
        return "schedule"
    return "manual"


def _sync_workflows(
    conn: sqlite3.Connection,
    tables: set[str],
    desired_workflows: tuple[dict[str, Any], ...],
    agent_ids: dict[str, str],
    channel_ids: dict[str, str],
    workflow_ids: dict[str, str],
    now_iso: str,
) -> None:
    if "workflows" not in tables:
        return
    wf_cols = _table_columns(conn, "workflows")
    existing_ids = {
        str(row[0])
        for row in conn.execute("SELECT workflow_id FROM workflows").fetchall()
    }
    kept_ids = set(workflow_ids.values())
    for removed_id in existing_ids - kept_ids:
        conn.execute("DELETE FROM workflows WHERE workflow_id = ?", (removed_id,))

    for wf in sorted(
        desired_workflows,
        key=lambda w: unicodedata.normalize("NFC", str(w["title"])),
    ):
        title = str(wf["title"])
        workflow_id = workflow_ids[title]
        graph = wf.get("graph", {})
        strokes_json = json.dumps(list(graph.get("strokes", [])), ensure_ascii=False)
        cols = ["workflow_id", "title", "strokes_json", "updated_at"]
        vals: list[Any] = [workflow_id, title, strokes_json, now_iso]
        if "created_at" in wf_cols:
            cols.append("created_at")
            vals.append(now_iso)
        update_parts = [
            "title = excluded.title",
            "strokes_json = excluded.strokes_json",
            "updated_at = excluded.updated_at",
        ]
        if "graph_revision" in wf_cols:
            update_parts.append("graph_revision = workflows.graph_revision + 1")
        conn.execute(
            f"""
            INSERT INTO workflows ({", ".join(cols)})
            VALUES ({_placeholders(len(cols))})
            ON CONFLICT(workflow_id) DO UPDATE SET {", ".join(update_parts)}
            """,
            vals,
        )

        if "workflow_edges" in tables:
            conn.execute("DELETE FROM workflow_edges WHERE workflow_id = ?", (workflow_id,))
        if "workflow_triggers" in tables:
            conn.execute("DELETE FROM workflow_triggers WHERE workflow_id = ?", (workflow_id,))
        if "workflow_nodes" in tables:
            conn.execute("DELETE FROM workflow_nodes WHERE workflow_id = ?", (workflow_id,))
            for position, node in enumerate(graph.get("nodes", [])):
                fields = copy.deepcopy(node.get("fields", {}))
                if isinstance(fields.get("agentId"), str) and fields["agentId"] in agent_ids:
                    fields["agentId"] = agent_ids[fields["agentId"]]
                if isinstance(fields.get("channelId"), str) and fields["channelId"] in channel_ids:
                    fields["channelId"] = channel_ids[fields["channelId"]]
                node_agent_id = (
                    fields["agentId"]
                    if isinstance(fields.get("agentId"), str) and fields["agentId"]
                    else None
                )
                size = node.get("size") or {}
                schedule_json = (
                    json.dumps(node["schedule"], ensure_ascii=False)
                    if node.get("kind") == "trigger" and node.get("schedule") is not None
                    else None
                )
                conn.execute(
                    """
                    INSERT INTO workflow_nodes (
                        workflow_id, node_id, position, kind, agent_id,
                        x, y, width, height, font, locked, fields_json, schedule_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        workflow_id,
                        str(node["id"]),
                        position,
                        str(node["kind"]),
                        node_agent_id,
                        float(node["at"]["x"]),
                        float(node["at"]["y"]),
                        float(size["width"]) if size.get("width") is not None else None,
                        float(size["height"]) if size.get("height") is not None else None,
                        float(size["font"]) if size.get("font") is not None else None,
                        1 if node.get("locked") else 0,
                        json.dumps(fields, ensure_ascii=False),
                        schedule_json,
                    ),
                )
                if node.get("kind") == "trigger" and "workflow_triggers" in tables:
                    trig_kind = _workflow_trigger_kind(node)
                    trig_tz = (
                        str(fields["timezone"])
                        if isinstance(fields.get("timezone"), str)
                        else None
                    )
                    conn.execute(
                        """
                        INSERT INTO workflow_triggers (
                            workflow_id, node_id, kind, timezone, schedule_json, next_due_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, NULL, ?)
                        """,
                        (
                            workflow_id,
                            str(node["id"]),
                            trig_kind,
                            trig_tz,
                            schedule_json if trig_kind == "schedule" else None,
                            now_iso,
                        ),
                    )
        if "workflow_edges" in tables:
            for position, edge in enumerate(graph.get("edges", [])):
                conn.execute(
                    """
                    INSERT INTO workflow_edges (
                        workflow_id, edge_id, position, from_node_id, to_node_id, port_type, branch
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        workflow_id,
                        str(edge["id"]),
                        position,
                        str(edge["from"]),
                        str(edge["to"]),
                        str(edge["type"]),
                        str(edge["branch"]) if edge.get("branch") is not None else None,
                    ),
                )


def _apply_database_sidecar_ownership(
    db_path: Path,
    owner: tuple[int, int] | None,
) -> None:
    if owner is None:
        return
    for candidate in (
        db_path,
        db_path.parent / f"{db_path.name}-wal",
        db_path.parent / f"{db_path.name}-shm",
        db_path.parent / f"{db_path.name}-journal",
    ):
        if is_regular_file(candidate):
            apply_ownership(candidate, owner)


def apply_database_changes(
    db_path: Path,
    desired: DesiredState,
    plan: Plan,
    *,
    agents_root: Path | None = None,
    owner: tuple[int, int] | None = None,
    storage: SafeStorageResolver | None = None,
    cached_webhook_bindings: Sequence[WebhookRoutineBinding] = (),
) -> tuple[
    dict[str, str],
    dict[str, str],
    dict[str, str],
    dict[str, str],
    tuple[WebhookRoutineBinding, ...],
]:
    if not is_regular_file(db_path):
        raise ApplyError(f"OpenBot database not found or not a regular file: {db_path}")

    existing_agent_ids = dict(plan.agent_ids)
    agent_ids = {
        str(agent["key"]): existing_agent_ids.get(str(agent["key"])) or f"agent-{uuid.uuid4()}"
        for agent in desired.agents
    }
    existing_channel_ids = dict(plan.channel_ids)
    channel_ids = {
        str(channel["key"]): existing_channel_ids.get(str(channel["key"])) or str(uuid.uuid4())
        for channel in desired.channels
    }
    existing_mcp_ids = dict(plan.mcp_ids)
    mcp_ids = {
        str(server["name"]): existing_mcp_ids.get(str(server["name"])) or f"mcp-{uuid.uuid4()}"
        for server in desired.mcp
    }
    existing_workflow_ids = dict(plan.workflow_ids)
    workflow_ids = {
        str(wf["title"]): existing_workflow_ids.get(str(wf["title"])) or str(uuid.uuid4())
        for wf in desired.workflows
    }

    now_iso = _utc_now_iso()
    base_agents_root = agents_root or default_agents_root(db_path.parent)

    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0)
    except sqlite3.Error as exc:
        raise ApplyError(f"failed to open OpenBot database at {db_path}: {exc}") from exc

    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("BEGIN IMMEDIATE")
        tables = _existing_tables(conn)
        if "projection_agents" not in tables:
            raise ApplyError("OpenBot database is missing projection_agents table")

        existing_rows = conn.execute(
            "SELECT agent_id, agent_json FROM projection_agents ORDER BY sort_order, agent_id"
        ).fetchall()
        existing_agents = {
            str(row[0]): json.loads(str(row[1]))
            for row in existing_rows
        }
        preserved_reserved_agents: list[tuple[str, dict[str, Any]]] = []
        for aid in existing_agents:
            if aid not in RESERVED_AGENT_IDS:
                continue
            preserved = copy.deepcopy(existing_agents[aid])
            if "id" not in preserved:
                preserved["id"] = aid
            preserved_reserved_agents.append((aid, preserved))
        final_agents: list[dict[str, Any]] = []
        created_workspaces: list[Path] = []
        for desired_agent in desired.agents:
            agent_id = agent_ids[str(desired_agent["key"])]
            if agent_id in RESERVED_AGENT_IDS:
                raise ApplyError(f"apply cannot target reserved OpenBot agent id: {agent_id!r}")
            existing = existing_agents.get(agent_id)
            ws_dir = base_agents_root / agent_id
            record = _apply_desired_agent_fields(
                desired_agent,
                existing,
                agent_id,
                str(ws_dir),
                now_iso,
            )
            final_agents.append(record)
            if existing is None:
                created_workspaces.append(Path(str(record["workspacePath"])))

        preserved_records = [record for _, record in preserved_reserved_agents]
        kept_agent_ids = {record["id"] for record in final_agents} | {
            aid for aid, _ in preserved_reserved_agents
        }
        removed_agent_ids = [aid for aid in existing_agents if aid not in kept_agent_ids]

        sequence = _record_agent_roster_event(
            conn,
            tables,
            [*final_agents, *preserved_records],
            now_iso,
        )
        _delete_removed_agents(conn, tables, removed_agent_ids, now_iso)

        agent_cols = _table_columns(conn, "projection_agents")
        for index, record in enumerate(final_agents):
            cols = ["agent_id", "thread_id", "model", "updated_at", "sort_order", "agent_json"]
            vals: list[Any] = [
                record["id"],
                record.get("threadId"),
                str(record.get("model") or ""),
                now_iso,
                index,
                json.dumps(record, ensure_ascii=False),
            ]
            if "last_event_sequence" in agent_cols:
                cols.append("last_event_sequence")
                vals.append(sequence)
            update_cols = [c for c in cols if c != "agent_id"]
            assignments = ", ".join(f"{c} = excluded.{c}" for c in update_cols)
            conn.execute(
                f"""
                INSERT INTO projection_agents ({", ".join(cols)})
                VALUES ({_placeholders(len(cols))})
                ON CONFLICT(agent_id) DO UPDATE SET {assignments}
                """,
                vals,
            )
        for offset, (reserved_id, _) in enumerate(preserved_reserved_agents):
            sort_order = len(final_agents) + offset
            if "last_event_sequence" in agent_cols:
                conn.execute(
                    "UPDATE projection_agents SET sort_order = ?, last_event_sequence = ? WHERE agent_id = ?",
                    (sort_order, sequence, reserved_id),
                )
            else:
                conn.execute(
                    "UPDATE projection_agents SET sort_order = ? WHERE agent_id = ?",
                    (sort_order, reserved_id),
                )

        (
            unmanaged_agent_routine_ids,
            resolved_agent_routine_ids,
            agent_webhook_bindings,
            created_agent_webhooks,
        ) = _sync_agent_routines(
            conn,
            tables,
            desired.agents,
            agent_ids,
            sequence,
            now_iso,
            planned_webhook_routine_ids=dict(plan.agent_webhook_routine_ids),
            cached_webhook_bindings=cached_webhook_bindings,
            storage=storage,
        )
        channel_webhook_bindings, created_channel_webhooks = _sync_channels_and_routines(
            conn,
            tables,
            desired.channels,
            agent_ids,
            channel_ids,
            sequence,
            now_iso,
            planned_webhook_routine_ids=dict(plan.channel_webhook_routine_ids),
            cached_webhook_bindings=cached_webhook_bindings,
            storage=storage,
        )
        if created_agent_webhooks + created_channel_webhooks > 0:
            total_webhook_routes = _count_total_webhook_routes(conn, tables)
            if total_webhook_routes > WEBHOOK_MAX_ROUTES:
                raise ApplyError(
                    f"webhook routes exceed OpenBot maximum of {WEBHOOK_MAX_ROUTES} "
                    f"({total_webhook_routes} total)"
                )
        applied_webhook_bindings = tuple(
            sorted(
                (*agent_webhook_bindings, *channel_webhook_bindings),
                key=lambda item: (item.owner_kind, item.key),
            )
        )
        _sync_mcp_servers(
            conn,
            tables,
            desired.mcp,
            mcp_ids,
            now_iso,
            desired_agents=desired.agents,
            agent_ids=agent_ids,
        )
        _sync_routine_flows(
            conn,
            tables,
            desired.settings,
            agent_ids,
            resolved_agent_routine_ids,
            unmanaged_agent_routine_ids,
            now_iso,
        )
        _sync_workflows(
            conn,
            tables,
            desired.workflows,
            agent_ids,
            channel_ids,
            workflow_ids,
            now_iso,
        )

        conn.commit()
        if owner is not None:
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
    except sqlite3.Error as exc:
        conn.rollback()
        raise ApplyError(f"failed applying database changes at {db_path}: {exc}") from exc
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
        _apply_database_sidecar_ownership(db_path, owner)

    for ws_dir in created_workspaces:
        ensure_directory(ws_dir, owner=owner)

    return agent_ids, channel_ids, mcp_ids, workflow_ids, applied_webhook_bindings