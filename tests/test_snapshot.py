from __future__ import annotations

import random
import tempfile
import unicodedata
import unittest
import uuid
from dataclasses import fields
from pathlib import Path
from typing import Any

from openbot_setup.constants import DEFAULT_SERVER_PREFERENCES, WORKFLOW_BUILDER_AGENT_ID
from openbot_setup.domain import ResourceBinding, WebhookRoutineBinding, is_valid_agent_key
from openbot_setup.openbot_db import OpenBotDatabaseSnapshot
from openbot_setup.openbot_files import OpenBotFilesSnapshot
from openbot_setup.snapshot import (
    _build_agent_keys,
    _to_kebab_key,
    build_export_snapshot,
)


def _empty_files_snapshot(
    *,
    sidebar_sections: tuple[dict[str, Any], ...] = (),
    sidebar_section_order: tuple[str, ...] = (),
    sidebar_agent_assignments: dict[str, str] | None = None,
    sidebar_agent_order: tuple[str, ...] = (),
    sidebar_layout_issues: tuple[str, ...] = (),
    mcp_server_agents: dict[str, frozenset[str] | None] | None = None,
    pinned_channel_ids: frozenset[str] = frozenset(),
) -> OpenBotFilesSnapshot:
    return OpenBotFilesSnapshot(
        server_preferences=dict(DEFAULT_SERVER_PREFERENCES),
        default_auto_approve=True,
        auto_approve_overrides={},
        pinned_agent_ids=frozenset(),
        agent_notification_levels={},
        sidebar_sections=sidebar_sections,
        sidebar_agent_assignments=sidebar_agent_assignments or {},
        sidebar_agent_order=sidebar_agent_order,
        custom_providers=(),
        custom_agents=(),
        vault_logins=(),
        vault_cards=(),
        vault_contacts=(),
        vault_api_keys=(),
        plain_agent_api_keys={},
        mcp_server_agents=mcp_server_agents or {},
        sidebar_section_order=sidebar_section_order,
        sidebar_layout_issues=sidebar_layout_issues,
        pinned_channel_ids=pinned_channel_ids,
    )


def _create_skill(workspace: Path, slug: str) -> None:
    skill_dir = workspace / ".agents" / "skills" / slug
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(f"# {slug}\n", encoding="utf-8")


def _sample_routine(routine_id: str) -> dict[str, Any]:
    return {
        "key": routine_id,
        "name": "Morning",
        "instruction": "Run",
        "active": True,
        "timezone": "UTC",
        "schedule": {"kind": "daily", "time": "09:00"},
    }


class SnapshotAgentKeyTests(unittest.TestCase):
    def test_substitutes_kebab_case_keys_and_extracts_instructions(self) -> None:
        alpha_id = "agent-00000000-0000-4000-8000-000000000001"
        beta_id = "agent-00000000-0000-4000-8000-000000000002"
        with tempfile.TemporaryDirectory() as tmp:
            ws_alpha = Path(tmp) / "ws-alpha"
            ws_beta = Path(tmp) / "ws-beta"
            _create_skill(ws_alpha, "skill-one")
            _create_skill(ws_alpha, "skill-two")
            _create_skill(ws_beta, "skill-three")
            (ws_beta / "AGENTS.md").write_text("Follow steps\n", encoding="utf-8")

            db = OpenBotDatabaseSnapshot(
                schema_version=73,
                agents=(
                    {
                        "id": alpha_id,
                        "name": "Alpha Planner",
                        "workspacePath": str(ws_alpha),
                    },
                    {
                        "id": beta_id,
                        "name": "Beta Runner",
                        "workspacePath": str(ws_beta),
                    },
                ),
                agent_routines={alpha_id: [_sample_routine("r-alpha")]},
                channels=(
                    {
                        "id": "ch-alpha",
                        "name": "alpha",
                        "members": [{"agentId": alpha_id}, {"agentId": beta_id}],
                        "leadAgentId": alpha_id,
                    },
                    {
                        "id": "ch-beta",
                        "name": "beta",
                        "members": [{"agentId": beta_id}, {"agentId": alpha_id}],
                        "leadAgentId": beta_id,
                    },
                ),
                channel_routines={},
                mcp_servers=(),
                routine_flow_links=(
                    {
                        "id": "link-1",
                        "routineId": "r-alpha",
                        "fromAgentId": alpha_id,
                        "toAgentId": beta_id,
                        "instruction": "handoff",
                    },
                ),
                routine_flow_positions={
                    alpha_id: [
                        {"nodeKey": f"agent:{beta_id}", "x": 10.0, "y": 20.0},
                        {"nodeKey": "routine:r-alpha", "x": 30.0, "y": 40.0},
                    ]
                },
                workflows=(
                    {
                        "title": "WF",
                        "graph": {
                            "nodes": [
                                {
                                    "id": "n1",
                                    "kind": "agent",
                                    "at": {"x": 0.0, "y": 0.0},
                                    "fields": {"agentId": alpha_id},
                                }
                            ],
                            "edges": [],
                            "strokes": [],
                        },
                        "format": 1,
                    },
                ),
            )
            files = _empty_files_snapshot(
                sidebar_sections=({"id": "s1", "name": "Ops"},),
                sidebar_agent_assignments={alpha_id: "s1", beta_id: "s1"},
                sidebar_agent_order=(beta_id, alpha_id),
            )

            snap = build_export_snapshot(db, files)

            self.assertEqual(snap.agents[0]["key"], "alpha-planner")
            self.assertEqual(snap.agents[0]["skills"], [])
            self.assertEqual(snap.agents[1]["key"], "beta-runner")
            self.assertEqual(snap.agents[1]["skills"], [])
            self.assertEqual(
                [(k, s) for k, s, _ in snap.cached_skills],
                [
                    ("alpha-planner", "skill-one"),
                    ("alpha-planner", "skill-two"),
                    ("beta-runner", "skill-three"),
                ],
            )
            self.assertEqual(
                tuple(f.name for f in fields(snap)),
                (
                    "agents",
                    "channels",
                    "mcp",
                    "workflows",
                    "settings",
                    "server",
                    "vault",
                    "schema_version",
                    "bindings",
                    "cached_skills",
                    "managed_skill_updates",
                    "skill_warnings",
                    "agent_instructions",
                    "channel_ids",
                    "workflow_ids",
                    "webhook_routine_bindings",
                ),
            )
            self.assertEqual(snap.agent_instructions, (("beta-runner", "Follow steps\n"),))
            self.assertEqual(
                snap.channels[0]["members"],
                ["alpha-planner", "beta-runner"],
            )
            self.assertEqual(snap.channels[0]["lead"], "alpha-planner")
            self.assertEqual(
                snap.channels[1]["members"],
                ["beta-runner", "alpha-planner"],
            )
            self.assertEqual(snap.channels[1]["lead"], "beta-runner")
            self.assertEqual(
                snap.settings["sidebarSections"],
                [{"name": "Ops", "agentKeys": ["alpha-planner", "beta-runner"], "channelKeys": []}],
            )
            self.assertEqual(
                snap.settings["routineFlows"],
                [
                    {
                        "routineKey": "r-alpha",
                        "fromAgentKey": "alpha-planner",
                        "toAgentKey": "beta-runner",
                        "instruction": "handoff",
                    }
                ],
            )
            self.assertEqual(
                snap.settings["routineFlowPositions"],
                [
                    {
                        "agentKey": "alpha-planner",
                        "nodeKey": "agent:beta-runner",
                        "x": 10.0,
                        "y": 20.0,
                    },
                    {
                        "agentKey": "alpha-planner",
                        "nodeKey": "routine:r-alpha",
                        "x": 30.0,
                        "y": 40.0,
                    },
                ],
            )
            self.assertEqual(
                snap.workflows[0]["graph"]["nodes"][0]["fields"]["agentId"],
                "alpha-planner",
            )

            (ws_alpha / "CLAUDE.md").write_text("Claude rules\n", encoding="utf-8")
            shared_two = Path(tmp) / "shared" / "group" / "skill-two"
            shared_two.mkdir(parents=True)
            (shared_two / "SKILL.md").write_text("# shared\n", encoding="utf-8")
            shared_one = Path(tmp) / "shared" / "group" / "skill-one"
            shared_one.mkdir(parents=True)
            (shared_one / "SKILL.md").write_text("# shared one\n", encoding="utf-8")
            meta_alpha = ws_alpha / ".openbot"
            meta_alpha.mkdir()
            (meta_alpha / "skills-lock.json").write_text(
                '{"version":1,"skills":{"id-1":{"slug":"skill-one"}}}\n',
                encoding="utf-8",
            )
            mixed = build_export_snapshot(
                db,
                files,
                shared_skills={"skill-one": shared_one, "skill-two": shared_two},
            )
            self.assertEqual(mixed.agents[0]["skills"], ["skill-two"])
            self.assertEqual(
                mixed.managed_skill_updates,
                (("skill-two", ws_alpha / ".agents" / "skills" / "skill-two"),),
            )
            self.assertEqual(
                mixed.skill_warnings,
                (
                    "managed skill 'skill-two' in agent 'alpha-planner' differs from library copy; "
                    "library copy overwritten",
                ),
            )
            self.assertEqual(
                [(k, s) for k, s, _ in mixed.cached_skills],
                [
                    ("alpha-planner", "skill-one"),
                    ("beta-runner", "skill-three"),
                ],
            )
            self.assertEqual(
                mixed.agent_instructions,
                (("alpha-planner", "Claude rules\n"), ("beta-runner", "Follow steps\n")),
            )

            no_ws_skills = build_export_snapshot(
                db,
                files,
                shared_skills={"skill-one": shared_one, "skill-two": shared_two},
                include_workspace_skills=False,
            )
            self.assertEqual(no_ws_skills.cached_skills, ())
            self.assertEqual(no_ws_skills.managed_skill_updates, ())
            self.assertEqual(no_ws_skills.skill_warnings, ())
            self.assertEqual(no_ws_skills.agents[0]["skills"], [])
            self.assertEqual(no_ws_skills.agents[1]["skills"], [])

    def test_to_kebab_key_formatting_edge_cases(self) -> None:
        cases = [
            ("Alpha Planner", "alpha-planner"),
            ("Beta Runner", "beta-runner"),
            ("AlphaPlanner", "alpha-planner"),
            ("APIClient", "api-client"),
            ("my-apiAgent v2", "my-api-agent-v2"),
            ("  Alpha   Planner!! ", "alpha-planner"),
            ("foo/bar/../baz", "foo-bar-baz"),
            ("café résumé", "café-résumé"),
            ("ΑΒΓ ΔΕΖ", "αβγ-δεζ"),
            ("\u0130", "i"),
            ("", ""),
            ("---", ""),
        ]
        for raw_name, expected in cases:
            self.assertEqual(_to_kebab_key(raw_name), expected, raw_name)
        self.assertTrue(is_valid_agent_key(_to_kebab_key("\u0130stanbul")))

        long_name = "alpha_beta_" * 20
        truncated = _to_kebab_key(long_name)
        self.assertLessEqual(len(truncated), 128)
        self.assertFalse(truncated.endswith("-"))
        self.assertNotIn("--", truncated)

    def test_fallback_when_name_is_empty_or_punctuation_only(self) -> None:
        keys = _build_agent_keys(
            (
                {"id": "agent-abc", "name": ""},
                {"id": "agent-def", "name": "---"},
                {"id": "---", "name": "!!!"},
                {"id": "///", "name": None},
            )
        )
        self.assertEqual(keys["agent-abc"], "agent-abc")
        self.assertEqual(keys["agent-def"], "agent-def")
        self.assertEqual(keys["---"], "agent-3")
        self.assertEqual(keys["///"], "agent-4")

    def test_collision_resolution_is_deterministic_in_both_orders(self) -> None:
        order_a = _build_agent_keys(
            (
                {"id": "1", "name": "Beta Runner"},
                {"id": "2", "name": "beta-runner"},
                {"id": "3", "name": "Beta Runner 2"},
            )
        )
        self.assertEqual(
            [order_a["1"], order_a["2"], order_a["3"]],
            ["beta-runner", "beta-runner-2", "beta-runner-2-2"],
        )

        order_b = _build_agent_keys(
            (
                {"id": "1", "name": "Beta Runner"},
                {"id": "3", "name": "Beta Runner 2"},
                {"id": "2", "name": "beta-runner"},
            )
        )
        self.assertEqual(
            [order_b["1"], order_b["3"], order_b["2"]],
            ["beta-runner", "beta-runner-2", "beta-runner-3"],
        )
        for key in (*order_a.values(), *order_b.values()):
            self.assertNotIn("--", key)

    def test_128_char_collision_respects_max_length(self) -> None:
        long_base = "a" * 128
        keys = _build_agent_keys(
            (
                {"id": "1", "name": long_base},
                {"id": "2", "name": long_base},
            )
        )
        self.assertEqual(len(keys["1"]), 128)
        self.assertEqual(len(keys["2"]), 128)
        self.assertTrue(keys["2"].endswith("-2"))
        self.assertNotEqual(keys["1"], keys["2"])

    def test_randomized_agent_key_invariants(self) -> None:
        rng = random.Random(42)
        alphabet = list(
            "abcxyzABCXYZ019_- !@#./\\éüñαβγ"
        )
        for trial in range(500):
            count = rng.randint(1, 8)
            agents: list[dict[str, Any]] = []
            raw_ids: list[str] = []
            for _ in range(count):
                raw_id = f"agent-{uuid.UUID(int=rng.getrandbits(128))}"
                raw_ids.append(raw_id)
                name_len = rng.randint(0, 40)
                if rng.random() < 0.25 and agents:
                    name = str(rng.choice(agents)["name"])
                else:
                    name = "".join(rng.choice(alphabet) for _ in range(name_len))
                agents.append(
                    {
                        "id": raw_id,
                        "name": name,
                        "workspacePath": f"/nonexistent/{trial}/{raw_id}",
                    }
                )

            db = OpenBotDatabaseSnapshot(
                schema_version=73,
                agents=tuple(agents),
                agent_routines={},
                channels=(
                    {
                        "id": "ch-1",
                        "name": "main",
                        "members": [{"agentId": aid} for aid in raw_ids],
                        "leadAgentId": raw_ids[0],
                    },
                ),
                channel_routines={},
                mcp_servers=(),
                routine_flow_links=(),
                routine_flow_positions={},
                workflows=(),
            )
            snap1 = build_export_snapshot(db, _empty_files_snapshot())
            snap2 = build_export_snapshot(db, _empty_files_snapshot())

            keys1 = [entry["key"] for entry in snap1.agents]
            keys2 = [entry["key"] for entry in snap2.agents]
            self.assertEqual(keys1, keys2)
            self.assertEqual(len({k.casefold() for k in keys1}), len(keys1))

            for raw_agent, entry, raw_id in zip(agents, snap1.agents, raw_ids, strict=True):
                key = entry["key"]
                self.assertTrue(is_valid_agent_key(key), key)
                if _to_kebab_key(str(raw_agent["name"])):
                    self.assertNotEqual(key, raw_id)
                    self.assertTrue(all(raw_id not in skill for skill in entry["skills"]))

            channel = snap1.channels[0]
            self.assertEqual(channel["members"], keys1)
            self.assertEqual(channel["lead"], keys1[0])
            for raw_agent, raw_id in zip(agents, raw_ids, strict=True):
                if _to_kebab_key(str(raw_agent["name"])):
                    self.assertNotIn(raw_id, channel["members"])
                    self.assertNotEqual(raw_id, channel["lead"])

    def test_mcp_access_export_mapping_and_stale_agent_filtering(self) -> None:
        def _mcp_row(name: str, enabled: bool = True) -> dict[str, Any]:
            return {
                "id": "",
                "name": name,
                "transport": "stdio",
                "enabled": enabled,
                "command": name,
                "args": [],
                "env": [],
                "envPassthrough": [],
                "workingDirectory": "",
                "url": "",
                "headers": [],
            }

        db = OpenBotDatabaseSnapshot(
            schema_version=73,
            agents=(
                {"id": "agent-1", "name": "One"},
                {"id": "agent-2", "name": "Two"},
                {"id": "agent-3", "name": "Three"},
            ),
            agent_routines={},
            channels=(),
            channel_routines={},
            mcp_servers=(
                _mcp_row("mcp-missing"),
                _mcp_row("mcp-null"),
                _mcp_row("mcp-empty"),
                _mcp_row("mcp-partial", enabled=False),
                _mcp_row("mcp-explicit-all"),
            ),
            mcp_server_ids=("id-missing", "id-null", "id-empty", "id-partial", "id-all"),
            routine_flow_links=(),
            routine_flow_positions={},
            workflows=(),
        )
        files = _empty_files_snapshot(
            mcp_server_agents={
                "id-null": None,
                "id-empty": frozenset(),
                "id-partial": frozenset({"agent-2", "agent-stale"}),
                "id-all": frozenset({"agent-1", "agent-2", "agent-3"}),
            }
        )
        snap = build_export_snapshot(db, files)
        self.assertEqual(
            [(m["name"], m["allowAllAgents"]) for m in snap.mcp],
            [
                ("mcp-missing", True),
                ("mcp-null", True),
                ("mcp-empty", False),
                ("mcp-partial", False),
                ("mcp-explicit-all", False),
            ],
        )
        by_key = {a["key"]: a["mcpServers"] for a in snap.agents}
        self.assertEqual(
            by_key,
            {
                "one": ["mcp-explicit-all"],
                "two": ["mcp-explicit-all", "mcp-partial"],
                "three": ["mcp-explicit-all"],
            },
        )

    def test_snapshot_sorts_unordered_collections_ascending_and_pairs_ids(self) -> None:
        def _routine(key: str, *, once: bool = False, active: bool = True) -> dict[str, Any]:
            return {
                "key": key,
                "name": key,
                "instruction": "Run",
                "active": active,
                "timezone": "UTC",
                "schedule": {"kind": "once", "date": "2026-12-10", "time": "09:00"} if once else {"kind": "daily", "time": "09:00"},
            }

        db = OpenBotDatabaseSnapshot(
            schema_version=73,
            agents=(
                {"id": "agent-1", "name": "Beta"},
                {"id": "agent-2", "name": "Alpha"},
            ),
            agent_routines={
                "agent-1": [
                    _routine("r-z", active=True),
                    _routine("r-paused", active=False),
                    _routine("o-z", once=True, active=True),
                    _routine("r-a", active=True),
                    _routine("o-a", once=True, active=False),
                ]
            },
            channels=(
                {
                    "id": "ch-z-id",
                    "name": "z-name",
                    "members": [{"agentId": "agent-1"}, {"agentId": "agent-2"}],
                    "leadAgentId": "agent-1",
                },
                {
                    "id": "ch-a-id",
                    "name": "a-name",
                    "members": [{"agentId": "agent-2"}, {"agentId": "agent-1"}],
                    "leadAgentId": "agent-2",
                },
            ),
            channel_routines={
                "ch-a-id": [
                    _routine("cr-z", active=True),
                    _routine("cr-paused", active=False),
                    _routine("co-z", once=True, active=True),
                    _routine("cr-a", active=True),
                    _routine("co-a", once=True, active=False),
                ]
            },
            mcp_servers=(),
            routine_flow_links=(
                {"id": "l4", "routineId": "r-paused", "fromAgentId": "agent-1", "toAgentId": "agent-2", "instruction": "paused"},
                {"id": "l3", "routineId": "o-z", "fromAgentId": "agent-1", "toAgentId": "agent-2", "instruction": "once"},
                {"id": "l2", "routineId": "r-z", "fromAgentId": "agent-1", "toAgentId": "agent-2", "instruction": "2"},
                {"id": "l1", "routineId": "r-a", "fromAgentId": "agent-1", "toAgentId": "agent-2", "instruction": "1"},
            ),
            routine_flow_positions={
                "agent-1": [
                    {"nodeKey": "routine:r-paused", "x": 40.0, "y": 40.0},
                    {"nodeKey": "routine:o-z", "x": 30.0, "y": 30.0},
                    {"nodeKey": "routine:r-z", "x": 20.0, "y": 20.0},
                    {"nodeKey": "agent:agent-2", "x": 10.0, "y": 10.0},
                ],
                "agent-2": [
                    {"nodeKey": "routine:r-a", "x": 5.0, "y": 5.0},
                ],
            },
            workflows=(
                {"title": "Zeta WF", "graph": {"nodes": [], "edges": [], "strokes": []}, "format": 1},
                {"title": "Alpha WF", "graph": {"nodes": [], "edges": [], "strokes": []}, "format": 1},
            ),
            workflow_ids=("wf-z", "wf-a"),
        )
        snap = build_export_snapshot(db, _empty_files_snapshot())
        self.assertEqual([r["key"] for r in snap.agents[0]["routines"]], ["r-a", "r-z"])
        self.assertEqual([r["active"] for r in snap.agents[0]["routines"]], [True, True])
        self.assertNotIn("oneTimeRoutines", snap.agents[0])
        self.assertEqual([c["key"] for c in snap.channels], ["ch-a-id", "ch-z-id"])
        self.assertEqual(snap.channel_ids, ("ch-a-id", "ch-z-id"))
        self.assertEqual(snap.channels[0]["members"], ["alpha", "beta"])
        self.assertEqual(snap.channels[1]["members"], ["beta", "alpha"])
        self.assertEqual([r["key"] for r in snap.channels[0]["routines"]], ["cr-a", "cr-z"])
        self.assertEqual([r["active"] for r in snap.channels[0]["routines"]], [True, True])
        self.assertNotIn("oneTimeRoutines", snap.channels[0])
        self.assertEqual([w["title"] for w in snap.workflows], ["Alpha WF", "Zeta WF"])
        self.assertEqual(snap.workflow_ids, ("wf-a", "wf-z"))
        self.assertEqual([f["routineKey"] for f in snap.settings["routineFlows"]], ["r-a", "r-z"])
        self.assertEqual(
            [(p["agentKey"], p["nodeKey"]) for p in snap.settings["routineFlowPositions"]],
            [("alpha", "routine:r-a"), ("beta", "agent:alpha"), ("beta", "routine:r-z")],
        )
        wf_bindings = {b.key: b.remote_id for b in snap.bindings if b.resource_type == "workflow"}
        self.assertEqual(wf_bindings, {"Alpha WF": "wf-a", "Zeta WF": "wf-z"})

    def test_snapshot_sidebar_nested_folders_channel_keys_and_order_independence(self) -> None:
        sec_root = "11111111-1111-4111-8111-111111111111"
        sec_child = "22222222-2222-4222-8222-222222222222"
        sec_grand = "33333333-3333-4333-8333-333333333333"
        sec_too_deep = "44444444-4444-4444-8444-444444444444"
        db = OpenBotDatabaseSnapshot(
            schema_version=73,
            agents=(
                {"id": "agent-z", "name": "Zeta"},
                {"id": "agent-a", "name": "Alpha"},
            ),
            agent_routines={},
            channels=(
                {
                    "id": "ch-z",
                    "name": "z-room",
                    "members": [{"agentId": "agent-a"}],
                    "leadAgentId": None,
                },
                {
                    "id": "ch-a",
                    "name": "a-room",
                    "members": [{"agentId": "agent-z"}],
                    "leadAgentId": None,
                },
            ),
            channel_routines={},
            mcp_servers=(),
            routine_flow_links=(),
            routine_flow_positions={},
            workflows=(),
        )
        base_sections = (
            {"id": sec_too_deep, "name": "Level3", "parentId": sec_grand},
            {"id": sec_root, "name": "Root"},
            {"id": sec_child, "name": "Child", "parentId": sec_root},
            {"id": sec_grand, "name": "Grand", "parentId": sec_child},
        )
        assignments = {
            "agent-z": sec_root,
            "agent-a": sec_root,
            "ch-z": sec_child,
            "ch-a": sec_child,
            "orphan-chat": sec_grand,
        }
        snap1 = build_export_snapshot(
            db,
            _empty_files_snapshot(
                sidebar_sections=base_sections,
                sidebar_section_order=("people", "unassigned", sec_root, sec_child, sec_grand, sec_too_deep),
                sidebar_agent_assignments=assignments,
                sidebar_agent_order=("agent-z", "ch-z", "agent-a", "ch-a"),
            ),
        )
        snap2 = build_export_snapshot(
            db,
            _empty_files_snapshot(
                sidebar_sections=tuple(reversed(base_sections)),
                sidebar_section_order=(sec_root, sec_child, sec_grand, sec_too_deep, "unassigned", "people"),
                sidebar_agent_assignments=assignments,
                sidebar_agent_order=("ch-a", "agent-a", "ch-z", "agent-z"),
            ),
        )
        expected = [
            {"name": "Child", "parent": "Root", "agentKeys": [], "channelKeys": ["ch-a", "ch-z"]},
            {"name": "Grand", "parent": "Child", "agentKeys": [], "channelKeys": []},
            {"name": "Level3", "parent": "Child", "agentKeys": [], "channelKeys": []},
            {"name": "Root", "agentKeys": ["alpha", "zeta"], "channelKeys": []},
        ]
        self.assertEqual(snap1.settings["sidebarSections"], expected)
        self.assertEqual(snap2.settings["sidebarSections"], expected)

    def test_snapshot_channel_pinned_export_and_unpinned_omission(self) -> None:
        db = OpenBotDatabaseSnapshot(
            schema_version=73,
            agents=({"id": "agent-a", "name": "Alpha"},),
            agent_routines={},
            channels=(
                {
                    "id": "ch-pinned",
                    "name": "pinned-room",
                    "members": [{"agentId": "agent-a"}],
                    "leadAgentId": None,
                },
                {
                    "id": "ch-plain",
                    "name": "plain-room",
                    "members": [{"agentId": "agent-a"}],
                    "leadAgentId": None,
                },
                {
                    "id": "ch-empty-pinned",
                    "name": "empty-pinned",
                    "members": [],
                    "leadAgentId": None,
                },
            ),
            channel_routines={},
            mcp_servers=(),
            routine_flow_links=(),
            routine_flow_positions={},
            workflows=(),
        )
        snap = build_export_snapshot(
            db,
            _empty_files_snapshot(
                pinned_channel_ids=frozenset({"ch-pinned", "ch-empty-pinned", "ch-unknown"}),
            ),
        )
        by_key = {c["key"]: c for c in snap.channels}
        self.assertEqual(set(by_key.keys()), {"ch-pinned", "ch-plain"})
        self.assertTrue(by_key["ch-pinned"]["pinned"])
        self.assertNotIn("pinned", by_key["ch-plain"])

    def test_snapshot_excludes_reserved_workflow_builder_agent(self) -> None:
        db = OpenBotDatabaseSnapshot(
            schema_version=77,
            agents=(
                {"id": "agent-a", "name": "Alpha"},
                {
                    "id": WORKFLOW_BUILDER_AGENT_ID,
                    "name": "Workflow builder",
                    "title": "Workflow builder",
                    "avatarSeed": WORKFLOW_BUILDER_AGENT_ID,
                },
            ),
            agent_routines={},
            channels=(),
            channel_routines={},
            mcp_servers=(),
            routine_flow_links=(),
            routine_flow_positions={},
            workflows=(),
        )
        stale_bindings = (
            ResourceBinding(
                resource_type="agent",
                key="workflow-builder",
                remote_id=WORKFLOW_BUILDER_AGENT_ID,
                last_known_name="Workflow builder",
            ),
        )
        snap = build_export_snapshot(db, _empty_files_snapshot(), existing_bindings=stale_bindings)
        self.assertEqual([a["key"] for a in snap.agents], ["alpha"])
        self.assertNotIn(
            WORKFLOW_BUILDER_AGENT_ID,
            {b.remote_id for b in snap.bindings},
        )

    def test_snapshot_resolves_usage_limit_return_over_failover_model(self) -> None:
        db = OpenBotDatabaseSnapshot(
            schema_version=77,
            agents=(
                {
                    "id": "agent-a",
                    "name": "Alpha",
                    "provider": "antigravity",
                    "model": "gemini-helium",
                    "reasoningEffort": "xhigh",
                    "fastMode": False,
                    "providerAccountId": "backup-acct",
                    "usageLimitReturn": {
                        "provider": "pi",
                        "model": "codex-pooler-hermes/gpt-6.3-astra",
                        "reasoningEffort": "high",
                        "fastMode": True,
                        "ultrafast": True,
                        "cause": "provider-error",
                    },
                },
            ),
            agent_routines={},
            channels=(),
            channel_routines={},
            mcp_servers=(),
            routine_flow_links=(),
            routine_flow_positions={},
            workflows=(),
        )
        snap = build_export_snapshot(db, _empty_files_snapshot())
        agent = snap.agents[0]
        self.assertEqual(agent["provider"], "pi")
        self.assertEqual(agent["model"], "codex-pooler-hermes/gpt-6.3-astra")
        self.assertEqual(agent["reasoningEffort"], "high")
        self.assertIs(agent["preferences"]["fastMode"], True)
        self.assertIs(agent["preferences"]["ultrafast"], True)

    def test_snapshot_runtime_override_variants_and_malformed_fallbacks(self) -> None:
        cases = [
            (
                "usage-limit-fast-false-clears-ultrafast",
                {
                    "id": "a",
                    "name": "A",
                    "provider": "antigravity",
                    "model": "gemini-helium",
                    "reasoningEffort": "xhigh",
                    "fastMode": True,
                    "ultrafast": True,
                    "usageLimitReturn": {
                        "provider": "pi",
                        "model": "gpt-6.3-astra",
                        "reasoningEffort": "high",
                        "fastMode": False,
                        "ultrafast": True,
                        "cause": "provider-error",
                    },
                },
                ("pi", "gpt-6.3-astra", "high", False, None),
            ),
            (
                "usage-limit-cross-provider-no-fast-clears-backup-fast",
                {
                    "id": "a",
                    "name": "A",
                    "provider": "codex",
                    "model": "gpt-5",
                    "reasoningEffort": "medium",
                    "fastMode": True,
                    "ultrafast": True,
                    "usageLimitReturn": {
                        "provider": "pi",
                        "model": "gpt-6.3-astra",
                        "reasoningEffort": "low",
                        "cause": "usage-limit",
                    },
                },
                ("pi", "gpt-6.3-astra", "low", False, None),
            ),
            (
                "usage-limit-same-provider-no-fast-keeps-fast",
                {
                    "id": "a",
                    "name": "A",
                    "provider": "pi",
                    "model": "backup-m",
                    "reasoningEffort": "medium",
                    "fastMode": True,
                    "ultrafast": True,
                    "usageLimitReturn": {
                        "provider": "pi",
                        "model": "orig-m",
                        "reasoningEffort": "high",
                    },
                },
                ("pi", "orig-m", "high", True, True),
            ),
            (
                "usage-limit-fast-true-without-ultrafast",
                {
                    "id": "a",
                    "name": "A",
                    "provider": "antigravity",
                    "model": "gemini-helium",
                    "reasoningEffort": "xhigh",
                    "fastMode": False,
                    "ultrafast": True,
                    "usageLimitReturn": {
                        "provider": "pi",
                        "model": "gpt-6.3-astra",
                        "reasoningEffort": "high",
                        "fastMode": True,
                    },
                },
                ("pi", "gpt-6.3-astra", "high", True, None),
            ),
            (
                "usage-limit-same-provider-fast-absent",
                {
                    "id": "a",
                    "name": "A",
                    "provider": "pi",
                    "model": "backup-m",
                    "reasoningEffort": "low",
                    "usageLimitReturn": {
                        "provider": "pi",
                        "model": "orig-m",
                        "reasoningEffort": "high",
                    },
                },
                ("pi", "orig-m", "high", None, None),
            ),
            (
                "pending-runtime-alone-cross-provider",
                {
                    "id": "a",
                    "name": "A",
                    "provider": "pi",
                    "model": "orig-m",
                    "reasoningEffort": "low",
                    "fastMode": True,
                    "ultrafast": True,
                    "pendingRuntime": {
                        "provider": "claude",
                        "model": "claude-sonnet-4-6",
                        "reasoningEffort": "high",
                    },
                },
                ("claude", "claude-sonnet-4-6", "high", False, None),
            ),
            (
                "pending-runtime-same-provider-keeps-fast",
                {
                    "id": "a",
                    "name": "A",
                    "provider": "pi",
                    "model": "orig-m",
                    "reasoningEffort": "low",
                    "fastMode": True,
                    "ultrafast": True,
                    "pendingRuntime": {
                        "provider": "pi",
                        "model": "next-m",
                        "reasoningEffort": "medium",
                    },
                },
                ("pi", "next-m", "medium", True, True),
            ),
            (
                "pending-runtime-overrides-usage-limit-return",
                {
                    "id": "a",
                    "name": "A",
                    "provider": "antigravity",
                    "model": "gemini-helium",
                    "reasoningEffort": "xhigh",
                    "fastMode": False,
                    "usageLimitReturn": {
                        "provider": "pi",
                        "model": "gpt-6.3-astra",
                        "reasoningEffort": "high",
                        "fastMode": True,
                        "ultrafast": True,
                    },
                    "pendingRuntime": {
                        "provider": "claude",
                        "model": "claude-opus-4-6",
                        "reasoningEffort": "medium",
                    },
                },
                ("claude", "claude-opus-4-6", "medium", False, None),
            ),
            (
                "malformed-pending-falls-through-to-usage-limit",
                {
                    "id": "a",
                    "name": "A",
                    "provider": "antigravity",
                    "model": "gemini-helium",
                    "reasoningEffort": "xhigh",
                    "pendingRuntime": {"provider": " ", "model": "bad"},
                    "usageLimitReturn": {
                        "provider": "pi",
                        "model": "gpt-6.3-astra",
                        "reasoningEffort": "high",
                    },
                },
                ("pi", "gpt-6.3-astra", "high", None, None),
            ),
            (
                "malformed-usage-limit-falls-back-to-top-level",
                {
                    "id": "a",
                    "name": "A",
                    "provider": "antigravity",
                    "model": "gemini-helium",
                    "reasoningEffort": "xhigh",
                    "usageLimitReturn": {"provider": "pi", "model": ""},
                    "pendingRuntime": "invalid",
                },
                ("antigravity", "gemini-helium", "xhigh", None, None),
            ),
            (
                "missing-effort-keeps-current-effort",
                {
                    "id": "a",
                    "name": "A",
                    "provider": "antigravity",
                    "model": "gemini-helium",
                    "reasoningEffort": "xhigh",
                    "usageLimitReturn": {
                        "provider": "pi",
                        "model": "gpt-6.3-astra",
                        "reasoningEffort": "  ",
                    },
                },
                ("pi", "gpt-6.3-astra", "xhigh", None, None),
            ),
        ]
        for label, record, expected in cases:
            with self.subTest(label=label):
                db = OpenBotDatabaseSnapshot(
                    schema_version=77,
                    agents=(record,),
                    agent_routines={},
                    channels=(),
                    channel_routines={},
                    mcp_servers=(),
                    routine_flow_links=(),
                    routine_flow_positions={},
                    workflows=(),
                )
                snap = build_export_snapshot(db, _empty_files_snapshot())
                agent = snap.agents[0]
                prefs = agent["preferences"]
                self.assertEqual(
                    (
                        agent["provider"],
                        agent["model"],
                        agent["reasoningEffort"],
                        prefs.get("fastMode"),
                        prefs.get("ultrafast"),
                    ),
                    expected,
                )

    def test_randomized_failover_snapshot_equals_pre_failover_property(self) -> None:
        rng = random.Random(20261219)
        providers = ["pi", "antigravity", "claude", "codex"]
        models = ["m-alpha", "m-beta", "m-gamma", "codex-pooler-hermes/gpt-6.3-astra"]
        efforts = ["low", "medium", "high", "xhigh"]
        causes = [None, "provider-error", "usage-limit"]
        accounts = [None, "acct-1", "acct-2"]

        for _ in range(250):
            orig_provider = rng.choice(providers)
            orig_model = rng.choice(models)
            orig_effort = rng.choice(efforts)
            orig_fast = rng.choice([None, False, True])
            orig_ultrafast = rng.choice([False, True]) if orig_fast is True else False
            orig_account = rng.choice(accounts)

            backup_provider = rng.choice(providers)
            backup_model = rng.choice(models)
            backup_effort = rng.choice(efforts)
            backup_account = rng.choice(accounts)
            cause = rng.choice(causes)

            pre_agent: dict[str, Any] = {
                "id": "agent-a",
                "name": "Alpha",
                "provider": orig_provider,
                "model": orig_model,
                "reasoningEffort": orig_effort,
            }
            if orig_fast is not None:
                pre_agent["fastMode"] = orig_fast
            if orig_ultrafast:
                pre_agent["ultrafast"] = True
            if orig_account is not None:
                pre_agent["providerAccountId"] = orig_account

            return_entry: dict[str, Any] = {
                "provider": orig_provider,
                "model": orig_model,
                "reasoningEffort": orig_effort,
            }
            if cause is not None:
                return_entry["cause"] = cause
            if orig_fast is True:
                return_entry["fastMode"] = True
                if orig_ultrafast:
                    return_entry["ultrafast"] = True
            if orig_account is not None:
                return_entry["providerAccountId"] = orig_account

            failed_agent: dict[str, Any] = {
                "id": "agent-a",
                "name": "Alpha",
                "provider": backup_provider,
                "model": backup_model,
                "reasoningEffort": backup_effort,
                "usageLimitReturn": return_entry,
            }
            if orig_fast is not None:
                failed_agent["fastMode"] = False if backup_provider != orig_provider else orig_fast
            if backup_provider == orig_provider and orig_ultrafast:
                failed_agent["ultrafast"] = True
            if backup_account is not None:
                failed_agent["providerAccountId"] = backup_account

            pre_db = OpenBotDatabaseSnapshot(
                schema_version=77,
                agents=(pre_agent,),
                agent_routines={},
                channels=(),
                channel_routines={},
                mcp_servers=(),
                routine_flow_links=(),
                routine_flow_positions={},
                workflows=(),
            )
            failed_db = OpenBotDatabaseSnapshot(
                schema_version=77,
                agents=(failed_agent,),
                agent_routines={},
                channels=(),
                channel_routines={},
                mcp_servers=(),
                routine_flow_links=(),
                routine_flow_positions={},
                workflows=(),
            )
            files = _empty_files_snapshot()
            pre_snap = build_export_snapshot(pre_db, files)
            failed_snap = build_export_snapshot(failed_db, files)
            self.assertEqual(failed_snap.agents, pre_snap.agents)

    def test_agent_allow_new_chat_override_inheritance_and_invalid_db_value(self) -> None:
        files = _empty_files_snapshot()
        cases: list[tuple[dict[str, Any], bool | None]] = [
            ({"id": "agent-inherit", "name": "Inherit"}, None),
            ({"id": "agent-on", "name": "On", "allowNewChat": True}, True),
            ({"id": "agent-off", "name": "Off", "allowNewChat": False}, False),
            ({"id": "agent-null", "name": "Null", "allowNewChat": None}, None),
            ({"id": "agent-str", "name": "Str", "allowNewChat": "true"}, None),
            ({"id": "agent-int", "name": "Int", "allowNewChat": 1}, None),
            ({"id": "agent-zero", "name": "Zero", "allowNewChat": 0}, None),
        ]
        for raw_agent, expected in cases:
            db = OpenBotDatabaseSnapshot(
                schema_version=77,
                agents=(raw_agent,),
                agent_routines={},
                channels=(),
                channel_routines={},
                mcp_servers=(),
                routine_flow_links=(),
                routine_flow_positions={},
                workflows=(),
            )
            snap = build_export_snapshot(db, files)
            prefs = snap.agents[0]["preferences"]
            if expected is None:
                self.assertNotIn("allowNewChat", prefs, msg=f"unexpected key for {raw_agent!r}")
            else:
                self.assertIs(prefs.get("allowNewChat"), expected, msg=f"wrong value for {raw_agent!r}")

    def test_snapshot_channel_retry_rule_and_parallel_limit_defaults_and_invalid_db_values(self) -> None:
        files = _empty_files_snapshot()
        cases: list[tuple[dict[str, Any], str | None, int | None]] = [
            ({}, None, None),
            ({"retryRule": "wait", "parallelLimit": 2}, None, None),
            ({"retryRule": "backup", "parallelLimit": 1}, "backup", 1),
            ({"retryRule": "lead", "parallelLimit": 8, "leadAgentId": None}, "lead", 8),
            ({"retryRule": "lead", "parallelLimit": 4, "leadAgentId": "agent-a"}, "lead", 4),
            ({"retryRule": None, "parallelLimit": None}, None, None),
            ({"retryRule": "", "parallelLimit": 0}, None, None),
            ({"retryRule": "WAIT", "parallelLimit": 9}, None, None),
            ({"retryRule": "invalid", "parallelLimit": -1}, None, None),
            ({"retryRule": 1, "parallelLimit": True}, None, None),
            ({"retryRule": True, "parallelLimit": False}, None, None),
            ({"retryRule": ["backup"], "parallelLimit": "4"}, None, None),
            ({"retryRule": "backup", "parallelLimit": 4.0}, "backup", None),
        ]
        for idx, (extra, expected_retry, expected_parallel) in enumerate(cases):
            raw_channel: dict[str, Any] = {
                "id": f"ch-{idx}",
                "name": f"room-{idx}",
                "members": [{"agentId": "agent-a"}],
                "leadAgentId": "agent-a",
                **extra,
            }
            db = OpenBotDatabaseSnapshot(
                schema_version=77,
                agents=({"id": "agent-a", "name": "Alpha"},),
                agent_routines={},
                channels=(raw_channel,),
                channel_routines={},
                mcp_servers=(),
                routine_flow_links=(),
                routine_flow_positions={},
                workflows=(),
            )
            snap = build_export_snapshot(db, files)
            exported = snap.channels[0]
            if expected_retry is None:
                self.assertNotIn("retryRule", exported, msg=f"unexpected retryRule for {extra!r}")
            else:
                self.assertEqual(exported.get("retryRule"), expected_retry, msg=f"wrong retryRule for {extra!r}")
            if expected_parallel is None:
                self.assertNotIn("parallelLimit", exported, msg=f"unexpected parallelLimit for {extra!r}")
            else:
                self.assertEqual(
                    exported.get("parallelLimit"),
                    expected_parallel,
                    msg=f"wrong parallelLimit for {extra!r}",
                )

    def test_snapshot_agent_memory_source_variants_and_mcp_exclusion(self) -> None:
        files = _empty_files_snapshot(
            mcp_server_agents={
                "mcp-regular": frozenset({"agent-hindsight-local"}),
                "memory-hindsight-agent-hindsight-local": frozenset(),
                "memory-hindsight-agent-hindsight-cloud": frozenset(),
                "memory-hindsight-agent-hindsight-cloud-key": frozenset(),
                "memory-hindsight-agent-hindsight-single": frozenset(),
                "memory-mem0-agent-mem0": frozenset(),
            }
        )
        memory_app_servers = {
            "memory-hindsight-agent-hindsight-local": {
                "id": "memory-hindsight-agent-hindsight-local",
                "name": "Hindsight memory-agent-hindsight-local",
                "transport": "http",
                "enabled": True,
                "command": "",
                "args": [],
                "env": [],
                "envPassthrough": [],
                "workingDirectory": "",
                "url": "http://localhost:8888/mcp#account-memory-agent-hindsight-local",
                "headers": [{"key": "Authorization", "value": "Bearer hs-local-token"}],
            },
            "memory-hindsight-agent-hindsight-cloud": {
                "id": "memory-hindsight-agent-hindsight-cloud",
                "name": "Hindsight memory-agent-hindsight-cloud",
                "transport": "http",
                "enabled": True,
                "command": "",
                "args": [],
                "env": [],
                "envPassthrough": [],
                "workingDirectory": "",
                "url": "https://api.hindsight.ai/mcp#account-memory-agent-hindsight-cloud",
                "headers": [],
            },
            "memory-hindsight-agent-hindsight-cloud-key": {
                "id": "memory-hindsight-agent-hindsight-cloud-key",
                "name": "Hindsight memory-agent-hindsight-cloud-key",
                "transport": "http",
                "enabled": True,
                "command": "",
                "args": [],
                "env": [],
                "envPassthrough": [],
                "workingDirectory": "",
                "url": "https://api.hindsight.ai/mcp#account-memory-agent-hindsight-cloud-key",
                "headers": [{"key": "Authorization", "value": "Bearer hs-cloud-token"}],
            },
            "memory-hindsight-agent-hindsight-single": {
                "id": "memory-hindsight-agent-hindsight-single",
                "name": "Hindsight memory-agent-hindsight-single",
                "transport": "http",
                "enabled": True,
                "command": "",
                "args": [],
                "env": [],
                "envPassthrough": [],
                "workingDirectory": "",
                "url": "http://localhost:8888/mcp/solo-bank/#account-memory-agent-hindsight-single",
                "headers": [],
            },
            "memory-mem0-agent-mem0": {
                "id": "memory-mem0-agent-mem0",
                "name": "Mem0 memory-agent-mem0",
                "transport": "http",
                "enabled": True,
                "command": "",
                "args": [],
                "env": [],
                "envPassthrough": [],
                "workingDirectory": "",
                "url": "https://mcp.mem0.ai/mcp/#account-memory-agent-mem0",
                "headers": [],
            },
        }
        agents = (
            {"id": "agent-openbot", "name": "OpenBot Default"},
            {"id": "agent-openbot-true", "name": "OpenBot True", "memory": True},
            {
                "id": "agent-off",
                "name": "Memory Off",
                "memory": False,
                "memorySource": {
                    "app": "hindsight",
                    "mcpServerId": "memory-hindsight-agent-off",
                    "bankId": "ignored",
                },
            },
            {
                "id": "agent-hindsight-local",
                "name": "Hindsight Local",
                "memory": True,
                "memorySource": {
                    "app": "hindsight",
                    "mcpServerId": "memory-hindsight-agent-hindsight-local",
                    "bankId": "team-bank",
                },
            },
            {
                "id": "agent-hindsight-cloud",
                "name": "Hindsight Cloud",
                "memory": True,
                "memorySource": {
                    "app": "hindsight",
                    "mcpServerId": "memory-hindsight-agent-hindsight-cloud",
                },
            },
            {
                "id": "agent-hindsight-cloud-key",
                "name": "Hindsight Cloud Key",
                "memory": True,
                "memorySource": {
                    "app": "hindsight",
                    "mcpServerId": "memory-hindsight-agent-hindsight-cloud-key",
                },
            },
            {
                "id": "agent-hindsight-single",
                "name": "Hindsight Single",
                "memory": True,
                "memorySource": {
                    "app": "hindsight",
                    "mcpServerId": "memory-hindsight-agent-hindsight-single",
                },
            },
            {
                "id": "agent-mem0",
                "name": "Mem0 Cloud",
                "memory": True,
                "memorySource": {
                    "app": "mem0",
                    "mcpServerId": "memory-mem0-agent-mem0",
                    "bankId": "ignored-for-mem0",
                },
            },
            {
                "id": "agent-malformed",
                "name": "Malformed Source",
                "memory": True,
                "memorySource": {"app": "unknown", "mcpServerId": "memory-unknown-agent"},
            },
        )
        regular_mcp = {
            "id": "",
            "name": "regular-mcp",
            "transport": "stdio",
            "enabled": True,
            "command": "npx",
            "args": ["-y", "regular-mcp"],
            "env": [],
            "envPassthrough": [],
            "workingDirectory": "",
            "url": "",
            "headers": [],
        }
        db = OpenBotDatabaseSnapshot(
            schema_version=77,
            agents=agents,
            agent_routines={},
            channels=(),
            channel_routines={},
            mcp_servers=(regular_mcp,),
            mcp_server_ids=("mcp-regular",),
            routine_flow_links=(),
            routine_flow_positions={},
            workflows=(),
            memory_app_mcp_servers=memory_app_servers,
        )
        snap = build_export_snapshot(db, files)
        by_key = {a["key"]: a for a in snap.agents}

        self.assertNotIn("memory", by_key["open-bot-default"]["preferences"])
        self.assertNotIn("memorySource", by_key["open-bot-default"]["preferences"])
        self.assertNotIn("memory", by_key["open-bot-true"]["preferences"])
        self.assertNotIn("memorySource", by_key["open-bot-true"]["preferences"])
        self.assertIs(by_key["memory-off"]["preferences"]["memory"], False)
        self.assertNotIn("memorySource", by_key["memory-off"]["preferences"])
        self.assertEqual(
            by_key["hindsight-local"]["preferences"]["memorySource"],
            {
                "app": "hindsight",
                "url": "http://localhost:8888/mcp",
                "apiKey": "hs-local-token",
                "bankId": "team-bank",
            },
        )
        self.assertEqual(
            by_key["hindsight-cloud"]["preferences"]["memorySource"],
            {"app": "hindsight"},
        )
        self.assertEqual(
            by_key["hindsight-cloud-key"]["preferences"]["memorySource"],
            {
                "app": "hindsight",
                "url": "https://api.hindsight.ai/mcp",
                "apiKey": "hs-cloud-token",
            },
        )
        self.assertEqual(
            by_key["hindsight-single"]["preferences"]["memorySource"],
            {
                "app": "hindsight",
                "url": "http://localhost:8888/mcp/solo-bank/",
            },
        )
        self.assertEqual(
            by_key["mem0-cloud"]["preferences"]["memorySource"],
            {"app": "mem0"},
        )
        self.assertNotIn("memorySource", by_key["malformed-source"]["preferences"])
        self.assertEqual([m["name"] for m in snap.mcp], ["regular-mcp"])
        self.assertEqual(by_key["hindsight-local"]["mcpServers"], ["regular-mcp"])
        self.assertEqual(
            [b.remote_id for b in snap.bindings if b.resource_type == "mcp"],
            ["mcp-regular"],
        )

    def test_snapshot_preserves_server_skill_limit(self) -> None:
        files = _empty_files_snapshot()
        files.server_preferences["skillLimit"] = {"limit": 256}
        db = OpenBotDatabaseSnapshot(
            schema_version=77,
            agents=(),
            agent_routines={},
            channels=(),
            channel_routines={},
            mcp_servers=(),
            routine_flow_links=(),
            routine_flow_positions={},
            workflows=(),
        )
        snap = build_export_snapshot(db, files)
        self.assertEqual(snap.server["skillLimit"], {"limit": 256})
        files.server_preferences["skillLimit"]["limit"] = 32
        self.assertEqual(snap.server["skillLimit"], {"limit": 256})

    def test_snapshot_channel_assignment_limit_defaults_and_invalid_db_values(self) -> None:
        files = _empty_files_snapshot()
        cases: list[tuple[dict[str, Any], int | None]] = [
            ({}, None),
            ({"assignmentLimit": 8}, None),
            ({"assignmentLimit": 1}, 1),
            ({"assignmentLimit": 16}, 16),
            ({"assignmentLimit": 64}, 64),
            ({"assignmentLimit": None}, None),
            ({"assignmentLimit": 0}, None),
            ({"assignmentLimit": -1}, None),
            ({"assignmentLimit": 65}, None),
            ({"assignmentLimit": True}, None),
            ({"assignmentLimit": False}, None),
            ({"assignmentLimit": "16"}, None),
            ({"assignmentLimit": 16.0}, None),
            ({"assignmentLimit": [16]}, None),
        ]
        for idx, (extra, expected) in enumerate(cases):
            raw_channel: dict[str, Any] = {
                "id": f"ch-assign-{idx}",
                "name": f"room-assign-{idx}",
                "members": [{"agentId": "agent-a"}],
                "leadAgentId": "agent-a",
                **extra,
            }
            db = OpenBotDatabaseSnapshot(
                schema_version=77,
                agents=({"id": "agent-a", "name": "Alpha"},),
                agent_routines={},
                channels=(raw_channel,),
                channel_routines={},
                mcp_servers=(),
                routine_flow_links=(),
                routine_flow_positions={},
                workflows=(),
            )
            snap = build_export_snapshot(db, files)
            exported = snap.channels[0]
            if expected is None:
                self.assertNotIn("assignmentLimit", exported, msg=f"unexpected assignmentLimit for {extra!r}")
            else:
                self.assertEqual(
                    exported.get("assignmentLimit"),
                    expected,
                    msg=f"wrong assignmentLimit for {extra!r}",
                )

    def test_snapshot_projects_webhook_routine_keys_and_remaps_routine_flows(self) -> None:
        files = _empty_files_snapshot()
        db = OpenBotDatabaseSnapshot(
            schema_version=92,
            agents=(
                {"id": "agent-1", "name": "Alpha"},
                {"id": "agent-2", "name": "Beta"},
            ),
            agent_routines={
                "agent-1": [
                    {
                        "key": "r-wh-uuid-1",
                        "name": "PR Review",
                        "instruction": "Review PR",
                        "active": True,
                        "timezone": "UTC",
                        "webhook": {
                            "eventType": "pull_request",
                            "filters": [{"pointer": "/action", "value": "opened"}],
                        },
                        "limitPolicy": "wait",
                        "missedPolicy": "skip",
                        "runIn": "thread",
                    }
                ]
            },
            channels=(
                {
                    "id": "ch-1",
                    "name": "ops",
                    "members": [{"agentId": "agent-1"}],
                    "leadAgentId": "agent-1",
                },
            ),
            channel_routines={
                "ch-1": [
                    {
                        "key": "cr-wh-uuid-1",
                        "name": "Deploy Hook",
                        "instruction": "Post summary",
                        "active": True,
                        "timezone": "UTC",
                        "webhook": {"eventType": None, "filters": []},
                        "limitPolicy": "wait",
                        "missedPolicy": "skip",
                    }
                ]
            },
            mcp_servers=(),
            routine_flow_links=(
                {
                    "id": "link-wh-1",
                    "routineId": "r-wh-uuid-1",
                    "fromAgentId": "agent-1",
                    "toAgentId": "agent-2",
                    "instruction": "handoff after webhook",
                },
            ),
            routine_flow_positions={
                "agent-1": [
                    {"nodeKey": "routine:r-wh-uuid-1", "x": 12.0, "y": 34.0},
                    {"nodeKey": "agent:agent-2", "x": 56.0, "y": 78.0},
                ]
            },
            workflows=(),
            agent_webhook_routes={"r-wh-uuid-1": "route-agent-1"},
            channel_webhook_routes={"cr-wh-uuid-1": "route-ch-1"},
        )
        existing_wh_bindings = (
            WebhookRoutineBinding("agent", "pr-review", "agent-1", "r-wh-uuid-1", "route-old", "Old Name"),
            WebhookRoutineBinding("channel", "deploy-hook", "ch-1", "cr-wh-uuid-1", "route-ch-old", "Old Ch"),
        )
        snap = build_export_snapshot(
            db,
            files,
            existing_webhook_bindings=existing_wh_bindings,
        )
        self.assertEqual(snap.agents[0]["routines"][0]["key"], "pr-review")
        self.assertEqual(
            snap.agents[0]["routines"][0]["webhook"],
            {"eventType": "pull_request", "filters": [{"pointer": "/action", "value": "opened"}]},
        )
        self.assertNotIn("schedule", snap.agents[0]["routines"][0])
        self.assertEqual(snap.channels[0]["routines"][0]["key"], "deploy-hook")
        self.assertEqual(
            snap.settings["routineFlows"],
            [
                {
                    "routineKey": "pr-review",
                    "fromAgentKey": "alpha",
                    "toAgentKey": "beta",
                    "instruction": "handoff after webhook",
                }
            ],
        )
        self.assertEqual(
            snap.settings["routineFlowPositions"],
            [
                {"agentKey": "alpha", "nodeKey": "agent:beta", "x": 56.0, "y": 78.0},
                {"agentKey": "alpha", "nodeKey": "routine:pr-review", "x": 12.0, "y": 34.0},
            ],
        )
        self.assertEqual(
            snap.webhook_routine_bindings,
            (
                WebhookRoutineBinding("agent", "pr-review", "agent-1", "r-wh-uuid-1", "route-agent-1", "PR Review"),
                WebhookRoutineBinding("channel", "deploy-hook", "ch-1", "cr-wh-uuid-1", "route-ch-1", "Deploy Hook"),
            ),
        )
