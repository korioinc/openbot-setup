from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from openbot_setup.constants import (
    AGENT_API_KEYS_DIRNAME,
    AGENT_NOTIFICATION_LEVELS_FILENAME,
    CUSTOM_AGENTS_FILENAME,
    CUSTOM_PROVIDERS_FILENAME,
    DEFAULT_SERVER_PREFERENCES,
    MCP_ACCESS_FILENAME,
    SIDEBAR_LAYOUT_FILENAME,
    SIDEBAR_PINS_FILENAME,
    SKILL_OWNERSHIP_MARKER,
    VAULT_FILENAME,
    WRITTEN_KEYS_FILENAME,
)
from openbot_setup.errors import ExportError, VaultError
from openbot_setup.openbot_files import (
    SidebarLayoutSnapshot,
    discover_agent_skills,
    read_approval_automation,
    read_custom_agents,
    read_custom_providers,
    read_files_snapshot,
    read_mcp_access,
    read_plain_agent_api_keys,
    read_server_preferences,
    read_sidebar_layout,
    read_sidebar_pins,
    read_vault_record,
    resolve_sidebar_folder_parents,
    sidebar_folder_tree_order,
    validate_sidebar_layout_payload,
)
from openbot_setup.safe_storage import SafeStorageResolver


class OpenBotFilesTests(unittest.TestCase):
    def test_default_server_preferences_when_files_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prefs = read_server_preferences(Path(tmp))
            self.assertEqual(prefs, DEFAULT_SERVER_PREFERENCES)

    def test_server_preferences_overrides_and_model_visibility(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            (data_dir / "openbot-server-personality-v1.json").write_text(
                json.dumps({"version": 1, "responseStyle": "classic"}),
                encoding="utf-8",
            )
            (data_dir / "openbot-model-visibility-v1.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "providers": {
                            "pi": {"hidden": ["m2", "m1"]},
                            "anthropic": {"hidden": ["c2", "c1", "c2"]},
                            "empty": {"hidden": []},
                        },
                    }
                ),
                encoding="utf-8",
            )
            (data_dir / "openbot-machine-alerts-v1.json").write_text(
                json.dumps(
                    {
                        "version": 1,
                        "diskPercent": 85,
                        "memoryPercent": 80,
                        "cpuPercent": 90,
                        "responsibleMemberId": "member-123",
                    }
                ),
                encoding="utf-8",
            )
            (data_dir / AGENT_NOTIFICATION_LEVELS_FILENAME).write_text(
                json.dumps(
                    {
                        "version": 2,
                        "members": {
                            "owner": {
                                "server": "mentions",
                                "agents": {"agent-1": "all"},
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            prefs = read_server_preferences(data_dir)
            self.assertEqual(prefs["personality"], {"responseStyle": "classic"})
            self.assertEqual(
                prefs["modelVisibility"],
                [
                    {"provider": "anthropic", "hidden": ["c1", "c2"]},
                    {"provider": "pi", "hidden": ["m1", "m2"]},
                ],
            )
            self.assertEqual(
                prefs["machineAlerts"],
                {
                    "diskPercent": 85,
                    "memoryPercent": 80,
                    "cpuPercent": 90,
                    "responsibleMemberId": None,
                },
            )
            self.assertEqual(prefs["ownerNotificationLevel"], "mentions")

    def test_approval_automation_versions_and_sidebar_pins_layout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            self.assertEqual(read_approval_automation(data_dir), (True, {}))

            (data_dir / "openbot-approval-automation-v1.json").write_text(
                json.dumps({"version": 1, "turbo": False, "autoApproveAgentIds": ["a1"]}),
                encoding="utf-8",
            )
            self.assertEqual(read_approval_automation(data_dir), (True, {"a1": False}))

            (data_dir / "openbot-approval-automation-v3.json").write_text(
                json.dumps(
                    {
                        "version": 3,
                        "defaultAutoApprove": False,
                        "autoApproveOverrides": {"a2": True},
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(read_approval_automation(data_dir), (False, {"a2": True}))

            (data_dir / SIDEBAR_PINS_FILENAME).write_text(
                json.dumps(
                    {
                        "version": 1,
                        "members": {
                            "owner": {
                                "items": [
                                    {"kind": "agent", "id": "a2"},
                                    {"kind": "channel", "id": "c1"},
                                ],
                                "updatedAt": "2026-12-05T00:00:00Z",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(read_sidebar_pins(data_dir), frozenset({"a2"}))

            sec_id = "11111111-1111-4111-8111-111111111111"
            child_id = "22222222-2222-4222-8222-222222222222"
            (data_dir / SIDEBAR_LAYOUT_FILENAME).write_text(
                json.dumps(
                    {
                        "version": 2,
                        "revision": 1,
                        "sections": [
                            {"id": sec_id, "name": "Dev"},
                            {"id": child_id, "name": "Backend", "parentId": sec_id},
                        ],
                        "order": ["people", "unassigned", sec_id, child_id],
                        "agentAssignments": {"a2": sec_id, "ch1": child_id},
                        "agentOrder": ["a2", "ch1"],
                    }
                ),
                encoding="utf-8",
            )
            layout = read_sidebar_layout(data_dir)
            self.assertEqual(
                layout,
                SidebarLayoutSnapshot(
                    sections=(
                        {"id": sec_id, "name": "Dev"},
                        {"id": child_id, "name": "Backend", "parentId": sec_id},
                    ),
                    section_order=("people", "unassigned", sec_id, child_id),
                    assignments={"a2": sec_id, "ch1": child_id},
                    agent_order=("a2", "ch1"),
                    issues=(),
                ),
            )

            (data_dir / SIDEBAR_LAYOUT_FILENAME).write_text(
                json.dumps(
                    {
                        "version": 2,
                        "revision": 1,
                        "sections": [{"id": "sec-1", "name": "Dev"}],
                        "order": ["sec-1"],
                        "agentAssignments": {"a2": "sec-1"},
                        "agentOrder": ["a2"],
                    }
                ),
                encoding="utf-8",
            )
            legacy_layout = read_sidebar_layout(data_dir)
            self.assertEqual(legacy_layout.sections, ({"id": "sec-1", "name": "Dev"},))
            self.assertEqual(legacy_layout.section_order, ("sec-1",))
            self.assertEqual(legacy_layout.assignments, {"a2": "sec-1"})
            self.assertEqual(legacy_layout.agent_order, ("a2",))
            self.assertEqual(legacy_layout.issues, ("order", "section_ids"))

    def test_discover_agent_skills_filters_managed_and_non_skill_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            managed = ws / ".agents" / "skills" / "openbot-data"
            managed.mkdir(parents=True)
            (managed / "SKILL.md").write_text("# managed", encoding="utf-8")
            (managed / SKILL_OWNERSHIP_MARKER).write_text("{}", encoding="utf-8")

            custom_a = ws / ".agents" / "skills" / "z-skill"
            custom_a.mkdir(parents=True)
            (custom_a / "SKILL.md").write_text("# z", encoding="utf-8")

            custom_b = ws / ".claude" / "skills" / "a-skill"
            custom_b.mkdir(parents=True)
            (custom_b / "SKILL.md").write_text("# a", encoding="utf-8")

            incomplete = ws / ".agents" / "skills" / "no-doc"
            incomplete.mkdir(parents=True)

            self.assertEqual(discover_agent_skills(str(ws)), ["a-skill", "z-skill"])

    def test_vault_and_custom_secrets_decryption_ignores_logins_cards_contacts(self) -> None:
        password = "vault-test-password"
        storage = SafeStorageResolver(password)
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            vault_payload = {
                "logins": [{"id": "l1", "website": "example.com", "username": "u", "password": "p", "notes": ""}],
                "cards": [{"id": "c1", "label": "card", "number": "4242"}],
                "contacts": [{"id": "k1", "label": "home"}],
                "apiKeys": [
                    {"id": "1", "name": "SHARED_TOKEN", "key": "shared-val", "notes": ""},
                    {
                        "id": "2",
                        "name": "AGENT_ONLY_KEY",
                        "key": "agent-val",
                        "notes": "",
                        "agents": ["agent-1"],
                    },
                ],
            }
            (data_dir / VAULT_FILENAME).write_text(
                json.dumps(
                    {
                        "version": 1,
                        "record": storage.encrypt_base64(json.dumps(vault_payload), "test-seed"),
                    }
                ),
                encoding="utf-8",
            )
            (data_dir / CUSTOM_PROVIDERS_FILENAME).write_text(
                json.dumps(
                    {
                        "version": 1,
                        "providers": [
                            {
                                "id": "local",
                                "name": "custom-provider",
                                "baseUrl": "http://provider.example.com/v1",
                                "models": [],
                                "harness": "pi",
                                "secret": storage.encrypt_base64(
                                    json.dumps(
                                        {
                                            "apiKey": "provider-secret-123",
                                            "headers": [{"key": "X-Auth", "value": "hdr-val"}],
                                        }
                                    ),
                                    "test-seed",
                                ),
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            (data_dir / CUSTOM_AGENTS_FILENAME).write_text(
                json.dumps(
                    {
                        "version": 1,
                        "agents": [
                            {
                                "id": "ca-1",
                                "name": "Custom CLI",
                                "command": "custom-cli",
                                "args": [],
                                "envNames": ["CLI_TOKEN"],
                                "secret": storage.encrypt_base64(
                                    json.dumps({"values": {"CLI_TOKEN": "cli-secret-val"}}),
                                    "test-seed",
                                ),
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            keys_dir = data_dir / AGENT_API_KEYS_DIRNAME / "agent-1"
            keys_dir.mkdir(parents=True)
            (keys_dir / WRITTEN_KEYS_FILENAME).write_text("AGENT_ONLY_KEY\n", encoding="utf-8")
            (keys_dir / "AGENT_ONLY_KEY").write_text("stale-mirror", encoding="utf-8")
            (keys_dir / "PLAIN_UNMIGRATED").write_text("plain-val\n", encoding="utf-8")

            snap = read_files_snapshot(data_dir, storage)
            self.assertEqual(len(snap.vault_api_keys), 2)
            self.assertEqual(len(snap.vault_logins), 1)
            self.assertEqual(len(snap.vault_cards), 1)
            self.assertEqual(len(snap.vault_contacts), 1)
            self.assertEqual(snap.custom_providers[0]["apiKey"], "provider-secret-123")
            self.assertEqual(
                snap.custom_providers[0]["headers"],
                [{"key": "X-Auth", "value": "hdr-val"}],
            )
            self.assertEqual(snap.custom_providers[0]["needsApiKey"], True)
            self.assertEqual(snap.custom_providers[0]["harness"], "pi")
            self.assertEqual(snap.custom_agents[0]["env"], {"CLI_TOKEN": "cli-secret-val"})
            self.assertEqual(snap.plain_agent_api_keys, {"agent-1": {"PLAIN_UNMIGRATED": "plain-val"}})

            wrong_storage = SafeStorageResolver("bad-password")
            with self.assertRaises(VaultError):
                read_vault_record(data_dir, wrong_storage)
            with self.assertRaises(VaultError):
                read_custom_providers(data_dir, wrong_storage)
            with self.assertRaises(VaultError):
                read_custom_agents(data_dir, wrong_storage)
            self.assertEqual(read_plain_agent_api_keys(data_dir), {"agent-1": {"PLAIN_UNMIGRATED": "plain-val"}})

    def test_read_mcp_access_missing_valid_and_invalid(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            self.assertEqual(read_mcp_access(data_dir), {})

            access_path = data_dir / MCP_ACCESS_FILENAME
            access_path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "revision": 4,
                        "servers": {
                            "mcp-all": {"agents": None, "everyone": "use", "roles": {}},
                            "mcp-none": {"agents": [], "everyone": "none", "roles": {"r1": "manage"}},
                            "mcp-some": {
                                "agents": ["agent-1", "agent-2"],
                                "everyone": "manage",
                                "roles": {"r2": "use"},
                            },
                        },
                        "memberServersLimited": True,
                    }
                ),
                encoding="utf-8",
            )
            self.assertEqual(
                read_mcp_access(data_dir),
                {
                    "mcp-all": None,
                    "mcp-none": frozenset(),
                    "mcp-some": frozenset({"agent-1", "agent-2"}),
                },
            )
            snap = read_files_snapshot(data_dir, SafeStorageResolver("pw"))
            self.assertEqual(snap.mcp_server_agents["mcp-some"], frozenset({"agent-1", "agent-2"}))

            invalid_payloads = [
                {"version": 2, "revision": 0, "servers": {}},
                {"version": True, "revision": 0, "servers": {}},
                {"version": 1, "revision": -1, "servers": {}},
                {"version": 1, "revision": True, "servers": {}},
                {"version": 1, "revision": 0, "servers": []},
                {"version": 1, "revision": 0, "servers": {"mcp-1": {"agents": None, "everyone": "use"}}},
                {
                    "version": 1,
                    "revision": 0,
                    "servers": {"mcp-1": {"agents": None, "everyone": "use", "roles": {}, "extra": 1}},
                },
                {
                    "version": 1,
                    "revision": 0,
                    "servers": {"mcp-1": {"agents": None, "everyone": "admin", "roles": {}}},
                },
                {
                    "version": 1,
                    "revision": 0,
                    "servers": {"mcp-1": {"agents": None, "everyone": "use", "roles": {"r1": "bad"}}},
                },
                {
                    "version": 1,
                    "revision": 0,
                    "servers": {"mcp-1": {"agents": "agent-1", "everyone": "use", "roles": {}}},
                },
                {
                    "version": 1,
                    "revision": 0,
                    "servers": {"mcp-1": {"agents": [""], "everyone": "use", "roles": {}}},
                },
            ]
            for payload in invalid_payloads:
                access_path.write_text(json.dumps(payload), encoding="utf-8")
                with self.assertRaises(ExportError):
                    read_mcp_access(data_dir)

    def test_sidebar_layout_validation_and_folder_tree_helpers(self) -> None:
        s1 = "11111111-1111-4111-8111-111111111111"
        s2 = "22222222-2222-4222-8222-222222222222"
        s3 = "33333333-3333-4333-8333-333333333333"
        s4 = "44444444-4444-4444-8444-444444444444"

        sections = [
            {"id": s1, "name": "L0"},
            {"id": s2, "name": "L1", "parentId": s1},
            {"id": s3, "name": "L2", "parentId": s2},
            {"id": s4, "name": "L3", "parentId": s3},
        ]
        clamped = resolve_sidebar_folder_parents(sections, ["people", "unassigned", s1, s2, s3, s4])
        self.assertEqual(clamped, {s2: s1, s3: s2, s4: s2})

        cyc_sections = [
            {"id": s1, "name": "A", "parentId": s2},
            {"id": s2, "name": "B", "parentId": s1},
            {"id": s3, "name": "C", "parentId": s3},
            {"id": s4, "name": "D", "parentId": "99999999-9999-4999-8999-999999999999"},
        ]
        resolved_cyc = resolve_sidebar_folder_parents(cyc_sections, ["people", "unassigned", s1, s2, s3, s4])
        self.assertEqual(resolved_cyc, {s1: s2})

        tree_order = sidebar_folder_tree_order(["people", s1, "unassigned", s3, s2], {s2: s1, s3: s2})
        self.assertEqual(tree_order, ["people", s1, s2, s3, "unassigned"])

        valid_payload = {
            "version": 2,
            "revision": 3,
            "sections": sections[:3],
            "order": ["people", "unassigned", s1, s2, s3],
            "agentAssignments": {"agent-1": s1, "ch-1": s3},
            "agentOrder": ["agent-1", "ch-1"],
        }
        self.assertEqual(validate_sidebar_layout_payload(valid_payload), ())

        non_tree_order = {**valid_payload, "order": ["people", "unassigned", s1, s3, s2]}
        self.assertEqual(validate_sidebar_layout_payload(non_tree_order), ("order",))

        too_deep_payload = {
            "version": 2,
            "revision": 1,
            "sections": sections,
            "order": ["people", "unassigned", s1, s2, s3, s4],
            "agentAssignments": {},
            "agentOrder": [],
        }
        self.assertEqual(validate_sidebar_layout_payload(too_deep_payload), ("parent_ids",))

        too_deep_non_tree = {
            **too_deep_payload,
            "order": ["people", "unassigned", s1, s2, s4, s3],
        }
        self.assertEqual(validate_sidebar_layout_payload(too_deep_non_tree), ("parent_ids",))

        bad_version = {**valid_payload, "version": 1}
        self.assertEqual(validate_sidebar_layout_payload(bad_version), ("version",))
