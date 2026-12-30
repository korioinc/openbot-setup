from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .constants import (
    RESERVED_AGENT_IDS,
    WEBHOOK_EVENT_TYPE_MAX_LENGTH,
    WEBHOOK_MAX_FILTERS,
)
from .domain import (
    canonical_webhook_config,
    is_agent_memory_app_server_id,
    is_managed_routine,
    is_valid_webhook_filter_pointer,
    is_valid_webhook_filter_value,
)
from .errors import ExportError
from .filesystem import is_regular_file


@dataclass(frozen=True)
class OpenBotDatabaseSnapshot:
    schema_version: int | None
    agents: tuple[dict[str, Any], ...]
    agent_routines: dict[str, list[dict[str, Any]]]
    channels: tuple[dict[str, Any], ...]
    channel_routines: dict[str, list[dict[str, Any]]]
    mcp_servers: tuple[dict[str, Any], ...]
    routine_flow_links: tuple[dict[str, Any], ...]
    routine_flow_positions: dict[str, list[dict[str, Any]]]
    workflows: tuple[dict[str, Any], ...]
    mcp_server_ids: tuple[str, ...] = ()
    workflow_ids: tuple[str, ...] = ()
    memory_app_mcp_servers: dict[str, dict[str, Any]] = field(default_factory=dict)
    agent_webhook_routes: dict[str, str] = field(default_factory=dict)
    channel_webhook_routes: dict[str, str] = field(default_factory=dict)


@contextmanager
def open_readonly_database(db_path: Path) -> Iterator[sqlite3.Connection]:
    if not is_regular_file(db_path):
        raise ExportError(f"OpenBot database not found or not a regular file: {db_path}")
    uri = f"file:{quote(db_path.resolve().as_posix(), safe='/:')}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    except sqlite3.Error as exc:
        raise ExportError(f"failed to open OpenBot database at {db_path}: {exc}") from exc
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def _existing_tables(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'"
    ).fetchall()
    return {str(row["name"]) for row in rows}


def _decode_json(raw: Any, label: str) -> Any:
    if not isinstance(raw, str):
        raise ExportError(f"{label}: expected JSON string")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ExportError(f"{label}: invalid JSON") from exc


def _decode_json_object(raw: Any, label: str) -> dict[str, Any]:
    parsed = _decode_json(raw, label)
    if not isinstance(parsed, dict):
        raise ExportError(f"{label}: expected JSON object")
    return parsed


def _decode_json_array(raw: Any, label: str) -> list[Any]:
    parsed = _decode_json(raw, label)
    if not isinstance(parsed, list):
        raise ExportError(f"{label}: expected JSON array")
    return parsed


def read_schema_version(conn: sqlite3.Connection, tables: set[str]) -> int | None:
    if "schema_migrations" not in tables:
        return None
    row = conn.execute("SELECT MAX(version) AS max_version FROM schema_migrations").fetchone()
    if row is None or row["max_version"] is None:
        return None
    return int(row["max_version"])


def read_agents(conn: sqlite3.Connection, tables: set[str]) -> list[dict[str, Any]]:
    if "projection_agents" not in tables:
        raise ExportError("OpenBot database is missing projection_agents table")
    rows = conn.execute(
        "SELECT agent_id, agent_json FROM projection_agents ORDER BY sort_order, agent_id"
    ).fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        agent_id = str(row["agent_id"])
        if agent_id in RESERVED_AGENT_IDS:
            continue
        agent = _decode_json_object(row["agent_json"], f"projection_agents[{agent_id}]")
        if "id" not in agent:
            agent["id"] = agent_id
        if str(agent["id"]) in RESERVED_AGENT_IDS:
            continue
        result.append(agent)
    return result


def _decode_webhook_config(
    raw_event_type: Any,
    raw_filters_json: Any,
    label: str,
) -> dict[str, Any]:
    if raw_event_type is not None:
        if (
            not isinstance(raw_event_type, str)
            or not raw_event_type.strip()
            or len(raw_event_type) > WEBHOOK_EVENT_TYPE_MAX_LENGTH
        ):
            raise ExportError(f"{label}.event_type: expected null or non-empty string")
    filters = _decode_json_array(raw_filters_json, f"{label}.filters_json")
    if len(filters) > WEBHOOK_MAX_FILTERS:
        raise ExportError(f"{label}.filters_json: exceeds maximum of {WEBHOOK_MAX_FILTERS} filters")
    for idx, item in enumerate(filters):
        if not isinstance(item, dict) or set(item.keys()) != {"pointer", "value"}:
            raise ExportError(f"{label}.filters_json[{idx}]: expected object with pointer and value")
        if not is_valid_webhook_filter_pointer(item["pointer"]):
            raise ExportError(f"{label}.filters_json[{idx}].pointer: invalid JSON Pointer")
        if not is_valid_webhook_filter_value(item["value"]):
            raise ExportError(f"{label}.filters_json[{idx}].value: expected JSON scalar")
    return canonical_webhook_config({"eventType": raw_event_type, "filters": filters})


def _read_agent_routines_with_webhooks(
    conn: sqlite3.Connection,
    tables: set[str],
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, str]]:
    if "projection_agent_routines" not in tables:
        return {}, {}
    by_agent: dict[str, list[dict[str, Any]]] = {}
    webhook_routes: dict[str, str] = {}
    webhook_routine_ids: set[str] = set()

    if "projection_routine_webhooks" in tables:
        rows = conn.execute(
            """
            SELECT
                r.routine_id,
                r.agent_id,
                r.name,
                r.instruction,
                r.active,
                r.timezone,
                r.limit_policy,
                r.missed_policy,
                r.run_in,
                w.route_id,
                w.event_type,
                w.filters_json
            FROM projection_agent_routines AS r
            INNER JOIN projection_routine_webhooks AS w ON w.routine_id = r.routine_id
            ORDER BY r.routine_id
            """
        ).fetchall()
        for row in rows:
            routine_id = str(row["routine_id"])
            webhook_routine_ids.add(routine_id)
            agent_id = str(row["agent_id"])
            if agent_id in RESERVED_AGENT_IDS:
                continue
            webhook = _decode_webhook_config(
                row["event_type"],
                row["filters_json"],
                f"projection_routine_webhooks[{routine_id}]",
            )
            is_active = bool(row["active"])
            if not is_managed_routine(None, is_active, webhook):
                continue
            route_id = row["route_id"]
            if not isinstance(route_id, str) or not route_id:
                raise ExportError(
                    f"projection_routine_webhooks[{routine_id}].route_id: expected non-empty string"
                )
            webhook_routes[routine_id] = route_id
            entry: dict[str, Any] = {
                "key": routine_id,
                "name": str(row["name"]),
                "instruction": str(row["instruction"]),
                "active": is_active,
                "timezone": str(row["timezone"]),
                "webhook": webhook,
            }
            if row["limit_policy"] is not None:
                entry["limitPolicy"] = str(row["limit_policy"])
            if row["missed_policy"] is not None:
                entry["missedPolicy"] = str(row["missed_policy"])
            if row["run_in"] is not None:
                entry["runIn"] = str(row["run_in"])
            by_agent.setdefault(agent_id, []).append(entry)

    if "projection_routine_triggers" in tables:
        rows = conn.execute(
            """
            SELECT
                r.routine_id,
                r.agent_id,
                r.name,
                r.instruction,
                r.active,
                r.timezone,
                r.limit_policy,
                r.missed_policy,
                r.run_in,
                t.schedule_json
            FROM projection_agent_routines AS r
            INNER JOIN projection_routine_triggers AS t ON t.routine_id = r.routine_id
            ORDER BY r.routine_id
            """
        ).fetchall()
        for row in rows:
            routine_id = str(row["routine_id"])
            if routine_id in webhook_routine_ids:
                continue
            agent_id = str(row["agent_id"])
            if agent_id in RESERVED_AGENT_IDS:
                continue
            schedule = _decode_json_object(
                row["schedule_json"],
                f"projection_routine_triggers[{routine_id}]",
            )
            is_active = bool(row["active"])
            if not is_managed_routine(schedule, is_active):
                continue
            entry = {
                "key": routine_id,
                "name": str(row["name"]),
                "instruction": str(row["instruction"]),
                "active": is_active,
                "timezone": str(row["timezone"]),
                "schedule": schedule,
            }
            if row["limit_policy"] is not None:
                entry["limitPolicy"] = str(row["limit_policy"])
            if row["missed_policy"] is not None:
                entry["missedPolicy"] = str(row["missed_policy"])
            if row["run_in"] is not None:
                entry["runIn"] = str(row["run_in"])
            by_agent.setdefault(agent_id, []).append(entry)

    for entries in by_agent.values():
        entries.sort(key=lambda item: str(item["key"]))
    return by_agent, webhook_routes


def read_agent_routines(
    conn: sqlite3.Connection,
    tables: set[str],
) -> dict[str, list[dict[str, Any]]]:
    by_agent, _ = _read_agent_routines_with_webhooks(conn, tables)
    return by_agent


def read_channels(conn: sqlite3.Connection, tables: set[str]) -> list[dict[str, Any]]:
    if "projection_channels" not in tables:
        return []
    rows = conn.execute(
        "SELECT channel_id, channel_json FROM projection_channels ORDER BY channel_id"
    ).fetchall()
    result: list[dict[str, Any]] = []
    for row in rows:
        channel_id = str(row["channel_id"])
        channel = _decode_json_object(
            row["channel_json"],
            f"projection_channels[{channel_id}]",
        )
        if "id" not in channel:
            channel["id"] = channel_id
        result.append(channel)
    return result


def _read_channel_routines_with_webhooks(
    conn: sqlite3.Connection,
    tables: set[str],
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, str]]:
    if "projection_channel_routines" not in tables:
        return {}, {}
    by_channel: dict[str, list[dict[str, Any]]] = {}
    webhook_routes: dict[str, str] = {}
    webhook_routine_ids: set[str] = set()

    if "projection_channel_routine_webhooks" in tables:
        rows = conn.execute(
            """
            SELECT
                r.routine_id,
                r.channel_id,
                r.name,
                r.instruction,
                r.active,
                r.timezone,
                r.limit_policy,
                r.missed_policy,
                w.route_id,
                w.event_type,
                w.filters_json
            FROM projection_channel_routines AS r
            INNER JOIN projection_channel_routine_webhooks AS w ON w.routine_id = r.routine_id
            ORDER BY r.routine_id
            """
        ).fetchall()
        for row in rows:
            routine_id = str(row["routine_id"])
            webhook_routine_ids.add(routine_id)
            channel_id = str(row["channel_id"])
            webhook = _decode_webhook_config(
                row["event_type"],
                row["filters_json"],
                f"projection_channel_routine_webhooks[{routine_id}]",
            )
            is_active = bool(row["active"])
            if not is_managed_routine(None, is_active, webhook):
                continue
            route_id = row["route_id"]
            if not isinstance(route_id, str) or not route_id:
                raise ExportError(
                    f"projection_channel_routine_webhooks[{routine_id}].route_id: expected non-empty string"
                )
            webhook_routes[routine_id] = route_id
            entry: dict[str, Any] = {
                "key": routine_id,
                "name": str(row["name"]),
                "instruction": str(row["instruction"]),
                "active": is_active,
                "timezone": str(row["timezone"]),
                "webhook": webhook,
            }
            if row["limit_policy"] is not None:
                entry["limitPolicy"] = str(row["limit_policy"])
            if row["missed_policy"] is not None:
                entry["missedPolicy"] = str(row["missed_policy"])
            by_channel.setdefault(channel_id, []).append(entry)

    if "projection_channel_routine_triggers" in tables:
        rows = conn.execute(
            """
            SELECT
                r.routine_id,
                r.channel_id,
                r.name,
                r.instruction,
                r.active,
                r.timezone,
                r.limit_policy,
                r.missed_policy,
                t.schedule_json
            FROM projection_channel_routines AS r
            INNER JOIN projection_channel_routine_triggers AS t ON t.routine_id = r.routine_id
            ORDER BY r.routine_id
            """
        ).fetchall()
        for row in rows:
            routine_id = str(row["routine_id"])
            if routine_id in webhook_routine_ids:
                continue
            channel_id = str(row["channel_id"])
            schedule = _decode_json_object(
                row["schedule_json"],
                f"projection_channel_routine_triggers[{routine_id}]",
            )
            is_active = bool(row["active"])
            if not is_managed_routine(schedule, is_active):
                continue
            entry = {
                "key": routine_id,
                "name": str(row["name"]),
                "instruction": str(row["instruction"]),
                "active": is_active,
                "timezone": str(row["timezone"]),
                "schedule": schedule,
            }
            if row["limit_policy"] is not None:
                entry["limitPolicy"] = str(row["limit_policy"])
            if row["missed_policy"] is not None:
                entry["missedPolicy"] = str(row["missed_policy"])
            by_channel.setdefault(channel_id, []).append(entry)

    for entries in by_channel.values():
        entries.sort(key=lambda item: str(item["key"]))
    return by_channel, webhook_routes


def read_channel_routines(
    conn: sqlite3.Connection,
    tables: set[str],
) -> dict[str, list[dict[str, Any]]]:
    by_channel, _ = _read_channel_routines_with_webhooks(conn, tables)
    return by_channel


def _read_mcp_servers_partitioned(
    conn: sqlite3.Connection,
    tables: set[str],
) -> tuple[list[dict[str, Any]], list[str], dict[str, dict[str, Any]]]:
    if "projection_mcp_servers" not in tables:
        return [], [], {}
    rows = conn.execute(
        """
        SELECT
            mcp_server_id,
            name,
            transport,
            enabled,
            command,
            args_json,
            env_json,
            env_passthrough_json,
            working_directory,
            url,
            headers_json
        FROM projection_mcp_servers
        ORDER BY position, mcp_server_id
        """
    ).fetchall()
    result: list[dict[str, Any]] = []
    server_ids: list[str] = []
    memory_app_servers: dict[str, dict[str, Any]] = {}
    for row in rows:
        server_id = str(row["mcp_server_id"])
        label = f"projection_mcp_servers[{server_id}]"
        entry = {
            "id": "",
            "name": str(row["name"]),
            "transport": str(row["transport"]),
            "enabled": bool(row["enabled"]),
            "command": str(row["command"]),
            "args": _decode_json_array(row["args_json"], f"{label}.args"),
            "env": _decode_json_array(row["env_json"], f"{label}.env"),
            "envPassthrough": _decode_json_array(
                row["env_passthrough_json"],
                f"{label}.envPassthrough",
            ),
            "workingDirectory": str(row["working_directory"]),
            "url": str(row["url"]),
            "headers": _decode_json_array(row["headers_json"], f"{label}.headers"),
        }
        if is_agent_memory_app_server_id(server_id):
            memory_app_servers[server_id] = {**entry, "id": server_id}
            continue
        server_ids.append(server_id)
        result.append(entry)
    return result, server_ids, memory_app_servers


def read_mcp_servers_with_ids(
    conn: sqlite3.Connection,
    tables: set[str],
) -> tuple[list[dict[str, Any]], list[str]]:
    servers, server_ids, _ = _read_mcp_servers_partitioned(conn, tables)
    return servers, server_ids


def read_mcp_servers(conn: sqlite3.Connection, tables: set[str]) -> list[dict[str, Any]]:
    servers, _ = read_mcp_servers_with_ids(conn, tables)
    return servers


def read_routine_flow_links(
    conn: sqlite3.Connection,
    tables: set[str],
) -> list[dict[str, Any]]:
    if "routine_flow_links" not in tables:
        return []
    rows = conn.execute(
        """
        SELECT link_id, routine_id, from_agent_id, to_agent_id, instruction
        FROM routine_flow_links
        ORDER BY routine_id, from_agent_id, to_agent_id, link_id
        """
    ).fetchall()
    return [
        {
            "id": str(row["link_id"]),
            "routineId": str(row["routine_id"]),
            "fromAgentId": str(row["from_agent_id"]),
            "toAgentId": str(row["to_agent_id"]),
            "instruction": str(row["instruction"]),
        }
        for row in rows
    ]


def read_routine_flow_positions(
    conn: sqlite3.Connection,
    tables: set[str],
) -> dict[str, list[dict[str, Any]]]:
    if "routine_flow_positions" not in tables:
        return {}
    rows = conn.execute(
        """
        SELECT canvas_agent_id, node_key, x, y
        FROM routine_flow_positions
        ORDER BY canvas_agent_id, node_key
        """
    ).fetchall()
    by_agent: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        agent_id = str(row["canvas_agent_id"])
        by_agent.setdefault(agent_id, []).append(
            {
                "nodeKey": str(row["node_key"]),
                "x": float(row["x"]),
                "y": float(row["y"]),
            }
        )
    return by_agent


def _workflow_node_from_row(row: sqlite3.Row) -> dict[str, Any]:
    node_id = str(row["node_id"])
    workflow_id = str(row["workflow_id"])
    node: dict[str, Any] = {
        "id": node_id,
        "kind": str(row["kind"]),
        "at": {
            "x": float(row["x"]),
            "y": float(row["y"]),
        },
    }
    size: dict[str, float] = {}
    for col in ("width", "height", "font"):
        if row[col] is not None:
            size[col] = float(row[col])
    if size:
        node["size"] = size
    if row["locked"] == 1:
        node["locked"] = True
    node["fields"] = _decode_json_object(
        row["fields_json"],
        f"workflow_nodes[{workflow_id}/{node_id}].fields",
    )
    if row["schedule_json"] is not None:
        node["schedule"] = _decode_json_object(
            row["schedule_json"],
            f"workflow_nodes[{workflow_id}/{node_id}].schedule",
        )
    return node


def _workflow_edge_from_row(row: sqlite3.Row) -> dict[str, Any]:
    edge: dict[str, Any] = {
        "id": str(row["edge_id"]),
        "from": str(row["from_node_id"]),
        "to": str(row["to_node_id"]),
        "type": str(row["port_type"]),
    }
    if row["branch"] is not None:
        edge["branch"] = str(row["branch"])
    return edge


def read_workflows_with_ids(
    conn: sqlite3.Connection,
    tables: set[str],
) -> tuple[list[dict[str, Any]], list[str]]:
    if "workflows" not in tables:
        return [], []
    workflow_rows = conn.execute(
        "SELECT workflow_id, title, strokes_json FROM workflows ORDER BY title, workflow_id"
    ).fetchall()
    nodes_by_workflow: dict[str, list[dict[str, Any]]] = {}
    if "workflow_nodes" in tables:
        node_rows = conn.execute(
            "SELECT * FROM workflow_nodes ORDER BY workflow_id, position, node_id"
        ).fetchall()
        for row in node_rows:
            nodes_by_workflow.setdefault(str(row["workflow_id"]), []).append(
                _workflow_node_from_row(row)
            )
    edges_by_workflow: dict[str, list[dict[str, Any]]] = {}
    if "workflow_edges" in tables:
        edge_rows = conn.execute(
            "SELECT * FROM workflow_edges ORDER BY workflow_id, position, edge_id"
        ).fetchall()
        for row in edge_rows:
            edges_by_workflow.setdefault(str(row["workflow_id"]), []).append(
                _workflow_edge_from_row(row)
            )
    workflows: list[dict[str, Any]] = []
    workflow_ids: list[str] = []
    for row in workflow_rows:
        workflow_id = str(row["workflow_id"])
        workflow_ids.append(workflow_id)
        strokes = _decode_json_array(
            row["strokes_json"],
            f"workflows[{workflow_id}].strokes",
        )
        workflows.append(
            {
                "title": str(row["title"]),
                "graph": {
                    "nodes": nodes_by_workflow.get(workflow_id, []),
                    "edges": edges_by_workflow.get(workflow_id, []),
                    "strokes": strokes,
                },
                "format": 1,
            }
        )
    return workflows, workflow_ids


def read_workflows(conn: sqlite3.Connection, tables: set[str]) -> list[dict[str, Any]]:
    workflows, _ = read_workflows_with_ids(conn, tables)
    return workflows


def read_database_snapshot(db_path: Path) -> OpenBotDatabaseSnapshot:
    with open_readonly_database(db_path) as conn:
        tables = _existing_tables(conn)
        try:
            schema_version = read_schema_version(conn, tables)
            agents = read_agents(conn, tables)
            agent_routines, agent_webhook_routes = _read_agent_routines_with_webhooks(conn, tables)
            channels = read_channels(conn, tables)
            channel_routines, channel_webhook_routes = _read_channel_routines_with_webhooks(
                conn,
                tables,
            )
            mcp_servers, mcp_server_ids, memory_app_mcp_servers = _read_mcp_servers_partitioned(
                conn,
                tables,
            )
            routine_flow_links = read_routine_flow_links(conn, tables)
            routine_flow_positions = read_routine_flow_positions(conn, tables)
            workflows, workflow_ids = read_workflows_with_ids(conn, tables)
        except sqlite3.Error as exc:
            raise ExportError(f"failed reading OpenBot database at {db_path}: {exc}") from exc
    return OpenBotDatabaseSnapshot(
        schema_version=schema_version,
        agents=tuple(agents),
        agent_routines=agent_routines,
        channels=tuple(channels),
        channel_routines=channel_routines,
        mcp_servers=tuple(mcp_servers),
        routine_flow_links=tuple(routine_flow_links),
        routine_flow_positions=routine_flow_positions,
        workflows=tuple(workflows),
        mcp_server_ids=tuple(mcp_server_ids),
        workflow_ids=tuple(workflow_ids),
        memory_app_mcp_servers=memory_app_mcp_servers,
        agent_webhook_routes=agent_webhook_routes,
        channel_webhook_routes=channel_webhook_routes,
    )
