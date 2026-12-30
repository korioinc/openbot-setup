from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from openbot_setup.constants import WORKFLOW_BUILDER_AGENT_ID
from openbot_setup.errors import ExportError
from openbot_setup.openbot_db import open_readonly_database, read_database_snapshot

V73_SCHEMA_SQL = """
CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);
CREATE TABLE orchestration_events (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    command_id TEXT NOT NULL,
    aggregate_type TEXT NOT NULL,
    aggregate_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    payload_json TEXT NOT NULL CHECK(json_valid(payload_json))
);
CREATE TABLE orchestration_command_receipts (
    command_id TEXT PRIMARY KEY,
    accepted_at TEXT NOT NULL,
    first_sequence INTEGER NOT NULL,
    last_sequence INTEGER NOT NULL,
    result_json TEXT NOT NULL CHECK(json_valid(result_json))
);
CREATE TABLE projection_threads (
    thread_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    title TEXT NOT NULL,
    active_turn_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_event_sequence INTEGER NOT NULL
);
CREATE TABLE projection_agents (
    agent_id TEXT PRIMARY KEY,
    thread_id TEXT,
    model TEXT NOT NULL,
    updated_at TEXT,
    sort_order INTEGER NOT NULL,
    agent_json TEXT NOT NULL CHECK(json_valid(agent_json)),
    last_event_sequence INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE projection_agent_memories (
    memory_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    text TEXT NOT NULL,
    normalized_text TEXT NOT NULL,
    origin TEXT NOT NULL CHECK(origin IN ('automatic', 'manual')),
    source_turn_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_event_sequence INTEGER NOT NULL DEFAULT 0,
    UNIQUE(agent_id, normalized_text)
);
CREATE TABLE projection_agent_routines (
    routine_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    name TEXT NOT NULL,
    instruction TEXT NOT NULL,
    active INTEGER NOT NULL CHECK(active IN (0, 1)),
    timezone TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_event_sequence INTEGER NOT NULL DEFAULT 0,
    limit_policy TEXT NOT NULL DEFAULT 'wait' CHECK(limit_policy IN ('wait', 'skip')),
    missed_policy TEXT NOT NULL DEFAULT 'skip' CHECK(missed_policy IN ('skip', 'run-once')),
    run_in TEXT NOT NULL DEFAULT 'chat' CHECK(run_in IN ('chat', 'thread'))
);
CREATE TABLE projection_routine_triggers (
    trigger_id TEXT PRIMARY KEY,
    routine_id TEXT NOT NULL REFERENCES projection_agent_routines(routine_id) ON DELETE CASCADE,
    schedule_json TEXT NOT NULL CHECK(json_valid(schedule_json)),
    next_run_at TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    last_event_sequence INTEGER NOT NULL DEFAULT 0,
    UNIQUE(routine_id)
);
CREATE TABLE projection_routine_webhooks (
    routine_id TEXT PRIMARY KEY REFERENCES projection_agent_routines(routine_id) ON DELETE CASCADE,
    route_id TEXT NOT NULL UNIQUE,
    event_type TEXT,
    filters_json TEXT NOT NULL CHECK(json_valid(filters_json)),
    secret_ciphertext TEXT NOT NULL,
    url TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_event_sequence INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE projection_webhook_route_revocations (
    route_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL
);
CREATE TABLE projection_webhook_receipts (
    receipt_id TEXT PRIMARY KEY,
    owner_kind TEXT NOT NULL CHECK(owner_kind IN ('agent', 'channel')),
    routine_id TEXT NOT NULL,
    delivery_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('started', 'ignored')),
    reason TEXT CHECK(reason IS NULL OR reason IN ('event-type', 'filter', 'inactive')),
    run_id TEXT,
    received_at TEXT NOT NULL,
    UNIQUE(owner_kind, routine_id, delivery_id)
);
CREATE TABLE projection_routine_runs (
    run_id TEXT PRIMARY KEY,
    routine_id TEXT NOT NULL REFERENCES projection_agent_routines(routine_id) ON DELETE CASCADE,
    agent_id TEXT NOT NULL,
    trigger_id TEXT,
    run_kind TEXT NOT NULL CHECK(run_kind IN ('scheduled', 'manual')),
    scheduled_for TEXT NOT NULL,
    routine_name TEXT NOT NULL,
    instruction TEXT NOT NULL,
    delivery_id TEXT,
    status TEXT NOT NULL CHECK(status IN ('queued', 'running', 'needs-attention', 'succeeded', 'failed', 'interrupted', 'cancelled')),
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_event_sequence INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE projection_channels (
    channel_id TEXT PRIMARY KEY,
    channel_json TEXT NOT NULL CHECK(json_valid(channel_json))
);
CREATE TABLE projection_channel_messages (
    channel_id TEXT NOT NULL REFERENCES projection_channels(channel_id),
    message_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    message_json TEXT NOT NULL CHECK(json_valid(message_json)),
    PRIMARY KEY(channel_id, message_id)
);
CREATE TABLE projection_channel_tasks (
    task_id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL REFERENCES projection_channels(channel_id),
    task_json TEXT NOT NULL CHECK(json_valid(task_json))
);
CREATE TABLE projection_channel_assignments (
    assignment_id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL REFERENCES projection_channels(channel_id),
    task_id TEXT NOT NULL REFERENCES projection_channel_tasks(task_id),
    delivery_id TEXT UNIQUE,
    assignment_json TEXT NOT NULL CHECK(json_valid(assignment_json))
);
CREATE TABLE projection_channel_contexts (
    channel_id TEXT NOT NULL REFERENCES projection_channels(channel_id),
    agent_id TEXT NOT NULL,
    thread_id TEXT NOT NULL UNIQUE REFERENCES projection_threads(thread_id),
    session_id TEXT,
    through_sequence INTEGER NOT NULL DEFAULT 0,
    summary_version INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(channel_id, agent_id)
);
CREATE TABLE projection_channel_summaries (
    channel_id TEXT PRIMARY KEY REFERENCES projection_channels(channel_id),
    version INTEGER NOT NULL,
    through_sequence INTEGER NOT NULL,
    text TEXT NOT NULL
);
CREATE TABLE projection_channel_reads (
    channel_id TEXT NOT NULL REFERENCES projection_channels(channel_id),
    member_id TEXT NOT NULL,
    through_sequence INTEGER NOT NULL,
    PRIMARY KEY(channel_id, member_id)
);
CREATE TABLE projection_channel_memories (
    memory_id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL REFERENCES projection_channels(channel_id) ON DELETE CASCADE,
    text TEXT NOT NULL,
    normalized_text TEXT NOT NULL,
    origin TEXT NOT NULL CHECK(origin IN ('automatic', 'manual')),
    source_turn_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_event_sequence INTEGER NOT NULL DEFAULT 0,
    UNIQUE(channel_id, normalized_text)
);
CREATE TABLE projection_channel_routines (
    routine_id TEXT PRIMARY KEY,
    channel_id TEXT NOT NULL REFERENCES projection_channels(channel_id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    instruction TEXT NOT NULL,
    active INTEGER NOT NULL CHECK(active IN (0, 1)),
    timezone TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_event_sequence INTEGER NOT NULL DEFAULT 0,
    limit_policy TEXT NOT NULL DEFAULT 'wait' CHECK(limit_policy IN ('wait', 'skip')),
    missed_policy TEXT NOT NULL DEFAULT 'skip' CHECK(missed_policy IN ('skip', 'run-once'))
);
CREATE TABLE projection_channel_routine_triggers (
    trigger_id TEXT PRIMARY KEY,
    routine_id TEXT NOT NULL REFERENCES projection_channel_routines(routine_id) ON DELETE CASCADE,
    schedule_json TEXT NOT NULL CHECK(json_valid(schedule_json)),
    next_run_at TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    last_event_sequence INTEGER NOT NULL DEFAULT 0,
    UNIQUE(routine_id)
);
CREATE TABLE projection_channel_routine_webhooks (
    routine_id TEXT PRIMARY KEY REFERENCES projection_channel_routines(routine_id) ON DELETE CASCADE,
    route_id TEXT NOT NULL UNIQUE,
    event_type TEXT,
    filters_json TEXT NOT NULL CHECK(json_valid(filters_json)),
    secret_ciphertext TEXT NOT NULL,
    url TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_event_sequence INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE projection_mcp_servers (
    mcp_server_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    transport TEXT NOT NULL CHECK(transport IN ('stdio', 'http')),
    enabled INTEGER NOT NULL CHECK(enabled IN (0, 1)),
    command TEXT NOT NULL,
    args_json TEXT NOT NULL CHECK(json_valid(args_json)),
    env_json TEXT NOT NULL CHECK(json_valid(env_json)),
    env_passthrough_json TEXT NOT NULL CHECK(json_valid(env_passthrough_json)),
    working_directory TEXT NOT NULL,
    url TEXT NOT NULL,
    headers_json TEXT NOT NULL CHECK(json_valid(headers_json)),
    position INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX mcp_servers_name ON projection_mcp_servers(name);
CREATE TABLE routine_flow_links (
    link_id TEXT PRIMARY KEY,
    routine_id TEXT NOT NULL REFERENCES projection_agent_routines(routine_id) ON DELETE CASCADE,
    from_agent_id TEXT NOT NULL,
    to_agent_id TEXT NOT NULL,
    instruction TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    CHECK(from_agent_id <> to_agent_id),
    UNIQUE(routine_id, from_agent_id, to_agent_id)
);
CREATE TABLE routine_flow_positions (
    canvas_agent_id TEXT NOT NULL,
    node_key TEXT NOT NULL,
    x REAL NOT NULL,
    y REAL NOT NULL,
    updated_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(canvas_agent_id, node_key)
);
CREATE TABLE routine_flow_steps (
    step_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES projection_routine_runs(run_id) ON DELETE CASCADE,
    agent_id TEXT NOT NULL,
    delivery_id TEXT,
    input TEXT NOT NULL,
    output TEXT,
    status TEXT NOT NULL CHECK(status IN ('running', 'succeeded', 'failed', 'skipped', 'cancelled')),
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(run_id, agent_id)
);
CREATE TABLE workflows (
    workflow_id TEXT PRIMARY KEY,
    title TEXT NOT NULL CHECK(length(title) BETWEEN 1 AND 160),
    graph_revision INTEGER NOT NULL DEFAULT 0 CHECK(graph_revision >= 0),
    strokes_json TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(strokes_json)),
    next_run_number INTEGER NOT NULL DEFAULT 1 CHECK(next_run_number >= 1),
    created_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    paused INTEGER NOT NULL DEFAULT 0 CHECK(paused IN (0, 1))
);
CREATE TABLE workflow_nodes (
    workflow_id TEXT NOT NULL REFERENCES workflows(workflow_id) ON DELETE CASCADE,
    node_id TEXT NOT NULL,
    position INTEGER NOT NULL CHECK(position >= 0),
    kind TEXT NOT NULL CHECK(kind IN ('text', 'prompt', 'asset', 'llm', 'agent', 'image', 'trigger', 'condition', 'approval', 'output', 'note', 'shape')),
    agent_id TEXT,
    x REAL NOT NULL,
    y REAL NOT NULL,
    width REAL,
    height REAL,
    font REAL,
    locked INTEGER NOT NULL DEFAULT 0 CHECK(locked IN (0, 1)),
    fields_json TEXT NOT NULL CHECK(json_valid(fields_json)),
    schedule_json TEXT CHECK(schedule_json IS NULL OR (kind = 'trigger' AND json_valid(schedule_json))),
    PRIMARY KEY(workflow_id, node_id)
);
CREATE TABLE workflow_edges (
    workflow_id TEXT NOT NULL,
    edge_id TEXT NOT NULL,
    position INTEGER NOT NULL CHECK(position >= 0),
    from_node_id TEXT NOT NULL,
    to_node_id TEXT NOT NULL,
    port_type TEXT NOT NULL CHECK(port_type IN ('text', 'image', 'file')),
    branch TEXT CHECK(branch IS NULL OR branch IN ('yes', 'no')),
    CHECK(from_node_id <> to_node_id),
    PRIMARY KEY(workflow_id, edge_id),
    FOREIGN KEY(workflow_id, from_node_id) REFERENCES workflow_nodes(workflow_id, node_id) ON DELETE CASCADE,
    FOREIGN KEY(workflow_id, to_node_id) REFERENCES workflow_nodes(workflow_id, node_id) ON DELETE CASCADE
);
CREATE TABLE workflow_triggers (
    workflow_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('manual', 'schedule', 'webhook')),
    timezone TEXT,
    schedule_json TEXT CHECK(schedule_json IS NULL OR json_valid(schedule_json)),
    next_due_at TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(workflow_id, node_id),
    FOREIGN KEY(workflow_id, node_id) REFERENCES workflow_nodes(workflow_id, node_id) ON DELETE CASCADE
);
"""


def create_empty_v73_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(V73_SCHEMA_SQL)
    conn.execute(
        "INSERT INTO schema_migrations (version, applied_at) VALUES (73, '2026-12-05T00:00:00Z')"
    )
    conn.commit()
    conn.close()


def create_fixture_db(db_path: Path) -> None:
    create_empty_v73_db(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(
        "INSERT INTO orchestration_events (event_id, command_id, aggregate_type, aggregate_id, event_type, occurred_at, payload_json) VALUES (?, ?, 'agents', 'agents', 'agent.created', '2026-12-05T01:00:00Z', ?)",
        (
            "ev-seed-1",
            "cmd-seed-1",
            json.dumps(
                {
                    "agents": [
                        {"id": "agent-a", "name": "Agent A", "description": "A"},
                        {"id": "agent-b", "name": "Agent B", "description": "B"},
                    ]
                }
            ),
        ),
    )
    conn.execute(
        "INSERT INTO orchestration_command_receipts VALUES (?, '2026-12-05T01:00:00Z', 1, 1, 'null')",
        ("cmd-seed-1",),
    )
    conn.execute(
        "INSERT INTO projection_agents VALUES (?, NULL, ?, ?, ?, ?, 1)",
        (
            "agent-b",
            "model-b",
            "2026-12-05T01:00:00Z",
            1,
            json.dumps(
                {
                    "id": "agent-b",
                    "name": "Agent B",
                    "title": "",
                    "description": "B",
                    "notifications": True,
                    "provider": "codex",
                    "model": "model-b",
                    "reasoningEffort": "low",
                    "threadId": None,
                    "workspacePath": str(db_path.parent / "workspaces" / "agent-b"),
                    "preview": "No messages yet",
                    "updatedAt": "2026-12-05T01:00:00Z",
                    "avatarSeed": "agent-b",
                    "avatarHue": None,
                    "avatarUrl": None,
                }
            ),
        ),
    )
    conn.execute(
        "INSERT INTO projection_agents VALUES (?, NULL, ?, ?, ?, ?, 1)",
        (
            "agent-a",
            "model-a",
            "2026-12-05T01:00:00Z",
            0,
            json.dumps(
                {
                    "id": "agent-a",
                    "name": "Agent A",
                    "title": "",
                    "description": "A",
                    "notifications": True,
                    "provider": "codex",
                    "model": "model-a",
                    "reasoningEffort": "low",
                    "threadId": None,
                    "workspacePath": str(db_path.parent / "workspaces" / "agent-a"),
                    "preview": "No messages yet",
                    "updatedAt": "2026-12-05T01:00:00Z",
                    "avatarSeed": "agent-a",
                    "avatarHue": None,
                    "avatarUrl": None,
                }
            ),
        ),
    )
    conn.execute(
        "INSERT INTO projection_agent_routines VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)",
        (
            "r-daily",
            "agent-a",
            "Daily",
            "Run daily",
            1,
            "UTC",
            "2026-12-05T01:00:00Z",
            "2026-12-05T02:00:00Z",
            "wait",
            "skip",
            "thread",
        ),
    )
    conn.execute(
        "INSERT INTO projection_routine_triggers VALUES (?, ?, ?, ?, '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)",
        ("t-daily", "r-daily", '{"kind":"daily","time":"09:00"}', "2026-12-06T00:00:00Z"),
    )
    conn.execute(
        "INSERT INTO projection_agent_routines VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)",
        (
            "r-webhook-only",
            "agent-a",
            "Webhook Only",
            "Should be excluded from scheduled routines",
            1,
            "UTC",
            "2026-12-05T01:00:00Z",
            "2026-12-05T01:00:00Z",
            "wait",
            "skip",
            "chat",
        ),
    )
    conn.execute(
        "INSERT INTO projection_channels VALUES (?, ?)",
        (
            "ch-1",
            json.dumps(
                {
                    "id": "ch-1",
                    "name": "general",
                    "title": "",
                    "instructions": "",
                    "members": [{"agentId": "agent-a"}],
                    "leadAgentId": "agent-a",
                    "archived": False,
                    "revision": 1,
                    "createdAt": "2026-12-05T01:00:00Z",
                }
            ),
        ),
    )
    conn.execute(
        "INSERT INTO projection_threads VALUES ('th-ch-1', 'agent-a', 'Thread', NULL, '2026-12-05T01:00:00Z', '2026-12-05T01:00:00Z', 1)"
    )
    conn.execute(
        "INSERT INTO projection_channel_contexts VALUES ('ch-1', 'agent-a', 'th-ch-1', NULL, 0, 0)"
    )
    conn.execute(
        "INSERT INTO projection_channel_routines VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
        (
            "cr-1",
            "ch-1",
            "Channel Routine",
            "Check channel",
            1,
            "UTC",
            "2026-12-05T01:00:00Z",
            "2026-12-05T02:00:00Z",
            "wait",
            "skip",
        ),
    )
    conn.execute(
        "INSERT INTO projection_channel_routine_triggers VALUES (?, ?, ?, ?, '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)",
        ("ct-1", "cr-1", '{"kind":"weekdays","time":"10:00"}', "2026-12-07T01:00:00Z"),
    )
    conn.execute(
        "INSERT INTO projection_mcp_servers VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '2026-12-05T01:00:00Z', '2026-12-05T01:00:00Z')",
        (
            "mcp-1",
            "custom-mcp",
            "stdio",
            1,
            "uvx",
            '["my-mcp"]',
            '[{"key":"API_KEY","value":"plain-mcp-secret"}]',
            '["PASS_ENV"]',
            "/tmp",
            "",
            "[]",
            0,
        ),
    )
    conn.execute(
        "INSERT INTO routine_flow_links VALUES (?, ?, ?, ?, ?, ?)",
        ("link-1", "r-daily", "agent-a", "agent-b", "handoff", "2026-12-05T01:00:00Z"),
    )
    conn.execute(
        "INSERT INTO routine_flow_positions VALUES (?, ?, ?, ?, '2026-12-05T01:00:00Z')",
        ("agent-a", "agent:agent-b", 120.5, 240.0),
    )
    conn.execute(
        "INSERT INTO workflows (workflow_id, title, strokes_json, created_at, updated_at) VALUES (?, ?, ?, '2026-12-05T03:00:00Z', ?)",
        ("wf-1", "Sample Workflow", "[]", "2026-12-05T03:00:00Z"),
    )
    conn.execute(
        "INSERT INTO workflow_nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "wf-1",
            "n1",
            0,
            "trigger",
            None,
            10.0,
            20.0,
            150.0,
            80.0,
            None,
            1,
            '{"trigger":"manual"}',
            None,
        ),
    )
    conn.execute(
        "INSERT INTO workflow_nodes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "wf-1",
            "n2",
            1,
            "agent",
            "agent-a",
            300.0,
            20.0,
            None,
            None,
            None,
            0,
            '{"agentId":"agent-a"}',
            None,
        ),
    )
    conn.execute(
        "INSERT INTO workflow_triggers VALUES ('wf-1', 'n1', 'manual', NULL, NULL, NULL, '2026-12-05T03:00:00Z')"
    )
    conn.execute(
        "INSERT INTO workflow_edges VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("wf-1", "e1", 0, "n1", "n2", "text", "yes"),
    )
    conn.commit()
    conn.close()


class OpenBotDatabaseTests(unittest.TestCase):
    def test_reads_ordered_entities_and_workflow_graph(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "openbot.db"
            create_fixture_db(db_path)

            snap = read_database_snapshot(db_path)
            self.assertEqual(snap.schema_version, 73)
            self.assertEqual([a["id"] for a in snap.agents], ["agent-a", "agent-b"])
            self.assertEqual([r["key"] for r in snap.agent_routines["agent-a"]], ["r-daily"])
            self.assertEqual(snap.agent_routines["agent-a"][0]["runIn"], "thread")
            self.assertEqual(len(snap.channel_routines["ch-1"]), 1)
            self.assertEqual(snap.mcp_servers[0]["id"], "")
            self.assertEqual(snap.mcp_server_ids, ("mcp-1",))
            self.assertEqual(
                snap.mcp_servers[0]["env"],
                [{"key": "API_KEY", "value": "plain-mcp-secret"}],
            )
            self.assertEqual(len(snap.routine_flow_links), 1)
            self.assertEqual(snap.routine_flow_positions["agent-a"][0]["x"], 120.5)
            self.assertEqual(len(snap.workflows), 1)
            self.assertEqual(snap.workflow_ids, ("wf-1",))
            wf = snap.workflows[0]
            self.assertEqual(wf["title"], "Sample Workflow")
            self.assertEqual(wf["graph"]["nodes"][0]["size"], {"width": 150.0, "height": 80.0})
            self.assertTrue(wf["graph"]["nodes"][0]["locked"])
            self.assertEqual(wf["graph"]["edges"][0]["branch"], "yes")

    def test_readonly_connection_rejects_writes_and_missing_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.db"
            with self.assertRaises(ExportError):
                read_database_snapshot(missing)

            db_path = Path(tmp) / "openbot.db"
            create_fixture_db(db_path)
            with open_readonly_database(db_path) as conn:
                with self.assertRaises(sqlite3.OperationalError):
                    conn.execute("DELETE FROM projection_agents")

    def test_reads_use_deterministic_ascending_order_over_timestamps_and_rowid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "openbot.db"
            create_empty_v73_db(db_path)
            conn = sqlite3.connect(db_path)
            conn.execute("PRAGMA foreign_keys = ON")

            for aid in ("agent-a", "agent-b", "agent-c"):
                conn.execute(
                    "INSERT INTO projection_agents VALUES (?, NULL, 'm', '2026-12-05T00:00:00Z', 0, ?, 1)",
                    (aid, json.dumps({"id": aid, "name": aid})),
                )

            conn.execute(
                "INSERT INTO projection_agent_routines VALUES ('r-zeta', 'agent-a', 'Zeta', 'Z', 1, 'UTC', '2026-12-05T00:00:00Z', '2026-12-06T12:00:00Z', 1, 'wait', 'skip', 'chat')"
            )
            conn.execute(
                "INSERT INTO projection_agent_routines VALUES ('r-alpha', 'agent-a', 'Alpha', 'A', 1, 'UTC', '2026-12-05T00:00:00Z', '2026-12-06T01:00:00Z', 1, 'wait', 'skip', 'chat')"
            )
            conn.execute(
                "INSERT INTO projection_routine_triggers VALUES ('t-z', 'r-zeta', '{\"kind\":\"daily\",\"time\":\"09:00\"}', '2026-12-06T09:00:00Z', '', '', 1)"
            )
            conn.execute(
                "INSERT INTO projection_routine_triggers VALUES ('t-a', 'r-alpha', '{\"kind\":\"daily\",\"time\":\"08:00\"}', '2026-12-06T08:00:00Z', '', '', 1)"
            )

            conn.execute(
                "INSERT INTO projection_channels VALUES ('ch-z', ?)",
                (json.dumps({"id": "ch-z", "name": "z", "members": [{"agentId": "agent-a"}]}),),
            )
            conn.execute(
                "INSERT INTO projection_channels VALUES ('ch-a', ?)",
                (json.dumps({"id": "ch-a", "name": "a", "members": [{"agentId": "agent-a"}]}),),
            )
            conn.execute(
                "INSERT INTO projection_channel_routines VALUES ('cr-zeta', 'ch-a', 'CZ', 'Z', 1, 'UTC', '2026-12-05T00:00:00Z', '2026-12-06T12:00:00Z', 1, 'wait', 'skip')"
            )
            conn.execute(
                "INSERT INTO projection_channel_routines VALUES ('cr-alpha', 'ch-a', 'CA', 'A', 1, 'UTC', '2026-12-05T00:00:00Z', '2026-12-06T01:00:00Z', 1, 'wait', 'skip')"
            )
            conn.execute(
                "INSERT INTO projection_channel_routine_triggers VALUES ('ct-z', 'cr-zeta', '{\"kind\":\"daily\",\"time\":\"09:00\"}', '2026-12-06T09:00:00Z', '', '', 1)"
            )
            conn.execute(
                "INSERT INTO projection_channel_routine_triggers VALUES ('ct-a', 'cr-alpha', '{\"kind\":\"daily\",\"time\":\"08:00\"}', '2026-12-06T08:00:00Z', '', '', 1)"
            )

            conn.execute(
                "INSERT INTO routine_flow_links VALUES ('link-9', 'r-zeta', 'agent-a', 'agent-b', 'late', '2026-12-05T01:00:00Z')"
            )
            conn.execute(
                "INSERT INTO routine_flow_links VALUES ('link-1', 'r-alpha', 'agent-a', 'agent-c', 'early', '2026-12-06T01:00:00Z')"
            )

            conn.execute(
                "INSERT INTO workflows (workflow_id, title, strokes_json, created_at, updated_at) VALUES ('wf-z', 'Zeta Flow', '[]', '2026-12-05T00:00:00Z', '2026-12-06T12:00:00Z')"
            )
            conn.execute(
                "INSERT INTO workflows (workflow_id, title, strokes_json, created_at, updated_at) VALUES ('wf-a', 'Alpha Flow', '[]', '2026-12-05T00:00:00Z', '2026-12-06T01:00:00Z')"
            )
            conn.commit()
            conn.close()

            snap = read_database_snapshot(db_path)
            self.assertEqual([r["key"] for r in snap.agent_routines["agent-a"]], ["r-alpha", "r-zeta"])
            self.assertEqual([c["id"] for c in snap.channels], ["ch-a", "ch-z"])
            self.assertEqual([r["key"] for r in snap.channel_routines["ch-a"]], ["cr-alpha", "cr-zeta"])
            self.assertEqual([l["routineId"] for l in snap.routine_flow_links], ["r-alpha", "r-zeta"])
            self.assertEqual([w["title"] for w in snap.workflows], ["Alpha Flow", "Zeta Flow"])
            self.assertEqual(snap.workflow_ids, ("wf-a", "wf-z"))

    def test_read_database_snapshot_excludes_workflow_builder_agent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "openbot.db"
            create_fixture_db(db_path)
            conn = sqlite3.connect(db_path)
            conn.execute(
                "INSERT INTO projection_agents VALUES (?, NULL, 'gpt-6-luna', NULL, 0, ?, 1)",
                (
                    WORKFLOW_BUILDER_AGENT_ID,
                    json.dumps(
                        {
                            "id": WORKFLOW_BUILDER_AGENT_ID,
                            "name": "Workflow builder",
                            "title": "Workflow builder",
                            "description": "",
                            "avatarSeed": WORKFLOW_BUILDER_AGENT_ID,
                            "avatarHue": None,
                            "avatarUrl": None,
                            "provider": "codex",
                            "model": "gpt-6-luna",
                            "reasoningEffort": "low",
                            "notifications": False,
                            "access": "full",
                            "computerUse": False,
                            "memory": False,
                            "threadId": None,
                            "workspacePath": str(Path(tmp) / WORKFLOW_BUILDER_AGENT_ID),
                            "preview": "No messages yet",
                            "updatedAt": None,
                        }
                    ),
                ),
            )
            conn.execute(
                "INSERT INTO projection_agent_routines VALUES ('r-wb', ?, 'Hidden', 'noop', 1, 'UTC', '2026-12-05T00:00:00Z', '2026-12-05T00:00:00Z', 1, 'wait', 'skip', 'chat')",
                (WORKFLOW_BUILDER_AGENT_ID,),
            )
            conn.execute(
                "INSERT INTO projection_routine_triggers VALUES ('t-wb', 'r-wb', '{\"kind\":\"daily\",\"time\":\"09:00\"}', '2026-12-06T09:00:00Z', '', '', 1)"
            )
            conn.commit()
            conn.close()

            snap = read_database_snapshot(db_path)
            self.assertNotIn(WORKFLOW_BUILDER_AGENT_ID, [a["id"] for a in snap.agents])
            self.assertNotIn(WORKFLOW_BUILDER_AGENT_ID, snap.agent_routines)

    def test_read_database_snapshot_excludes_one_time_and_inactive_routines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "openbot.db"
            create_fixture_db(db_path)
            conn = sqlite3.connect(db_path)
            conn.execute("PRAGMA foreign_keys = ON")

            conn.execute(
                "INSERT INTO projection_agent_routines VALUES ('r-disabled', 'agent-a', 'Disabled Weekly', 'Run weekly', 0, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'skip', 'chat')"
            )
            conn.execute(
                "INSERT INTO projection_routine_triggers VALUES ('t-disabled', 'r-disabled', '{\"kind\":\"weekly\",\"weekday\":1,\"time\":\"09:00\"}', '2026-12-07T09:00:00Z', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)"
            )
            conn.execute(
                "INSERT INTO projection_agent_routines VALUES ('r-paused-auto', 'agent-a', 'Local Completion Callback', 'Manual local completion event only', 0, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'skip', 'chat')"
            )
            conn.execute(
                "INSERT INTO projection_routine_triggers VALUES ('t-paused-auto', 'r-paused-auto', '{\"kind\":\"daily\",\"time\":\"09:00\"}', '2026-12-06T09:00:00Z', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)"
            )
            conn.execute(
                "INSERT INTO projection_agent_routines VALUES ('r-once-pending', 'agent-a', 'Pending Once', 'Remind once', 1, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'run-once', 'chat')"
            )
            conn.execute(
                "INSERT INTO projection_routine_triggers VALUES ('t-once-pending', 'r-once-pending', '{\"kind\":\"once\",\"date\":\"2026-12-20\",\"time\":\"09:00\"}', '2026-12-20T09:00:00Z', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)"
            )
            conn.execute(
                "INSERT INTO projection_agent_routines VALUES ('r-once-done', 'agent-a', 'Completed Once', 'Done once', 0, 'UTC', '2026-12-05T01:00:00Z', '2026-12-06T09:00:00Z', 1, 'wait', 'run-once', 'chat')"
            )
            conn.execute(
                "INSERT INTO projection_routine_triggers VALUES ('t-once-done', 'r-once-done', '{\"kind\":\"once\",\"date\":\"2026-12-06\",\"time\":\"09:00\"}', '2026-12-06T09:00:00Z', '2026-12-05T01:00:00Z', '2026-12-06T09:00:00Z', 1)"
            )

            conn.execute(
                "INSERT INTO projection_channel_routines VALUES ('cr-disabled', 'ch-1', 'Disabled Channel', 'Check weekly', 0, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'skip')"
            )
            conn.execute(
                "INSERT INTO projection_channel_routine_triggers VALUES ('ct-disabled', 'cr-disabled', '{\"kind\":\"weekly\",\"weekday\":5,\"time\":\"16:00\"}', '2026-12-11T16:00:00Z', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)"
            )
            conn.execute(
                "INSERT INTO projection_channel_routines VALUES ('cr-once-pending', 'ch-1', 'Channel Once Pending', 'Once', 1, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'run-once')"
            )
            conn.execute(
                "INSERT INTO projection_channel_routine_triggers VALUES ('ct-once-pending', 'cr-once-pending', '{\"kind\":\"once\",\"date\":\"2026-12-20\",\"time\":\"10:00\"}', '2026-12-20T10:00:00Z', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)"
            )
            conn.execute(
                "INSERT INTO projection_channel_routines VALUES ('cr-once-done', 'ch-1', 'Channel Once Done', 'Done', 0, 'UTC', '2026-12-05T01:00:00Z', '2026-12-06T10:00:00Z', 1, 'wait', 'run-once')"
            )
            conn.execute(
                "INSERT INTO projection_channel_routine_triggers VALUES ('ct-once-done', 'cr-once-done', '{\"kind\":\"once\",\"date\":\"2026-12-06\",\"time\":\"10:00\"}', '2026-12-06T10:00:00Z', '2026-12-05T01:00:00Z', '2026-12-06T10:00:00Z', 1)"
            )
            conn.commit()
            conn.close()

            snap = read_database_snapshot(db_path)
            self.assertEqual(
                [(r["key"], r["active"]) for r in snap.agent_routines["agent-a"]],
                [("r-daily", True)],
            )
            self.assertEqual(
                [(r["key"], r["active"]) for r in snap.channel_routines["ch-1"]],
                [("cr-1", True)],
            )

    def test_read_database_snapshot_reads_active_webhook_routines_and_excludes_inactive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "openbot.db"
            create_fixture_db(db_path)
            conn = sqlite3.connect(db_path)
            conn.execute("PRAGMA foreign_keys = ON")

            conn.execute(
                "INSERT INTO projection_agent_routines VALUES ('r-wh-active', 'agent-a', 'PR Opened', 'Review PR', 1, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'skip', 'thread')"
            )
            conn.execute(
                "INSERT INTO projection_routine_webhooks VALUES ('r-wh-active', 'route-agent-1', 'pull_request', ?, 'ZW5jcnlwdGVk', 'https://relay.example/wh/route-agent-1', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)",
                (json.dumps([{"pointer": "/action", "value": "opened"}]),),
            )
            conn.execute(
                "INSERT INTO projection_agent_routines VALUES ('r-wh-paused', 'agent-a', 'Paused Webhook', 'Skip me', 0, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'skip', 'chat')"
            )
            conn.execute(
                "INSERT INTO projection_routine_webhooks VALUES ('r-wh-paused', 'route-agent-paused', NULL, '[]', 'ZW5jcnlwdGVk', NULL, '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)"
            )
            conn.execute(
                "INSERT INTO projection_channel_routines VALUES ('cr-wh-active', 'ch-1', 'Deploy Alert', 'Notify channel', 1, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'skip', 'run-once')"
            )
            conn.execute(
                "INSERT INTO projection_channel_routine_webhooks VALUES ('cr-wh-active', 'route-ch-1', NULL, ?, 'ZW5jcnlwdGVk', 'https://relay.example/wh/route-ch-1', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)",
                (json.dumps([{"pointer": "/env", "value": "prod"}, {"pointer": "/ok", "value": False}]),),
            )
            conn.execute(
                "INSERT INTO projection_channel_routines VALUES ('cr-wh-paused', 'ch-1', 'Paused Channel Webhook', 'Skip', 0, 'UTC', '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1, 'wait', 'skip')"
            )
            conn.execute(
                "INSERT INTO projection_channel_routine_webhooks VALUES ('cr-wh-paused', 'route-ch-paused', 'deploy', '[]', 'ZW5jcnlwdGVk', NULL, '2026-12-05T01:00:00Z', '2026-12-05T02:00:00Z', 1)"
            )
            conn.commit()
            conn.close()

            snap = read_database_snapshot(db_path)
            agent_by_key = {r["key"]: r for r in snap.agent_routines["agent-a"]}
            self.assertEqual(sorted(agent_by_key), ["r-daily", "r-wh-active"])
            self.assertNotIn("schedule", agent_by_key["r-wh-active"])
            self.assertEqual(
                agent_by_key["r-wh-active"]["webhook"],
                {"eventType": "pull_request", "filters": [{"pointer": "/action", "value": "opened"}]},
            )
            self.assertEqual(snap.agent_webhook_routes, {"r-wh-active": "route-agent-1"})

            channel_by_key = {r["key"]: r for r in snap.channel_routines["ch-1"]}
            self.assertEqual(sorted(channel_by_key), ["cr-1", "cr-wh-active"])
            self.assertNotIn("schedule", channel_by_key["cr-wh-active"])
            self.assertEqual(
                channel_by_key["cr-wh-active"]["webhook"],
                {
                    "eventType": None,
                    "filters": [
                        {"pointer": "/env", "value": "prod"},
                        {"pointer": "/ok", "value": False},
                    ],
                },
            )
            self.assertEqual(snap.channel_webhook_routes, {"cr-wh-active": "route-ch-1"})